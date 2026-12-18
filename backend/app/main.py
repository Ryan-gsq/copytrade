from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api import auth, discover, feed, traders
from .api import settings as settings_api
from .config import Settings, get_settings
from .security import configure_logging
from .services.bootstrap import ensure_bootstrap
from .services.credentials import is_effective_password_default
from .wiring import build_runtime

logger = logging.getLogger(__name__)


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    cfg = custom_settings or get_settings()
    configure_logging(cfg.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        runtime = build_runtime(cfg)
        with runtime.session_factory() as session:
            ensure_bootstrap(session, cfg)
            default_pw = is_effective_password_default(session, cfg)
        if default_pw:
            if cfg.is_public_deployment:
                await runtime.aclose()
                raise RuntimeError("公网部署禁止使用默认管理员密码，请先修改 ADMIN_PASSWORD")
            logger.warning("ADMIN_PASSWORD is still set to the default placeholder! Please change it in .env or Settings.")
        ws_stop = asyncio.Event()
        ws_task: asyncio.Task[None] | None = None
        if cfg.enable_market_ws:
            ws_task = asyncio.create_task(runtime.market_cache.run_forever(ws_stop), name="api-market-ws")
        app.state.runtime = runtime
        app.state.settings = cfg
        app.state.engine = runtime.engine
        app.state.session_factory = runtime.session_factory
        app.state.exchanges = runtime.exchanges
        app.state.binance = runtime.default_exchange
        app.state.market_cache = runtime.market_cache
        logger.info("Copytrade API started (db=%s, session_ttl_days=%d)", cfg.database_path, cfg.session_ttl_days)
        try:
            yield
        finally:
            ws_stop.set()
            if ws_task is not None:
                ws_task.cancel()
                await asyncio.gather(ws_task, return_exceptions=True)
            await runtime.aclose()

    app = FastAPI(
        title="Copytrade 监控台 API",
        version="0.1.0",
        lifespan=lifespan,
    )

    origins = [o.strip() for o in cfg.cors_origins.split(",") if o.strip()]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    app.include_router(auth.router)
    app.include_router(traders.router)
    app.include_router(discover.router)
    app.include_router(feed.router)
    app.include_router(settings_api.router)
    return app


app = create_app()
