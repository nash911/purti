"""Purti api: REST endpoints, webhooks and health."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from purti_shared.config import Settings, get_settings
from purti_shared.db import ResilientStore, create_store

from .routers import elders, health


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
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_web_origins(settings),
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type"],
    )
    app.include_router(health.router)
    app.include_router(elders.router)
    return app


def _web_origins(settings: Settings) -> list[str]:
    origin = settings.public_web_url.rstrip("/")
    origins = [origin]
    if origin == "https://purti.tech":
        origins.append("https://www.purti.tech")
    if not settings.is_production:
        origins += ["http://localhost:8080", "http://127.0.0.1:8080"]
    return list(dict.fromkeys(origins))


app = create_app()
