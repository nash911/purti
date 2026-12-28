"""Purti api: REST endpoints, webhooks and health."""

import logging
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from purti_shared.config import Settings, get_settings
from purti_shared.db import ResilientStore, create_store
from purti_shared.limits import HourlyLimits

from .routers import callback, elders, health, internal, telephony


def create_app(settings: Settings | None = None, store: ResilientStore | None = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level.upper())
    store = store or create_store(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await store.start()
        yield
        await store.stop()

    app = FastAPI(
        title="Purti API",
        lifespan=lifespan,
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
    )
    app.state.settings = settings
    app.state.store = store
    app.state.third_party_calls = deque()  # When each recent call was placed.
    app.state.callbacks = HourlyLimits()
    app.state.alerts = HourlyLimits()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.web_origins,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type"],
    )
    app.include_router(health.router)
    app.include_router(elders.router)
    app.include_router(telephony.router)
    app.include_router(callback.router)
    app.include_router(internal.router)
    return app


app = create_app()
