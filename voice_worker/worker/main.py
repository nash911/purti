"""Purti voice worker: runs the voice agent for browser and phone calls."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from purti_shared.config import Settings, get_settings
from purti_shared.db import ResilientStore, create_store

# Imported at startup so the first call does not wait for the audio models' libraries.
from . import pipeline  # noqa: F401


def create_app(settings: Settings | None = None, store: ResilientStore | None = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level.upper())
    store = store or create_store(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await store.start()
        yield
        await store.stop()

    app = FastAPI(title="Purti voice worker", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.store = store

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "voice-worker"}

    return app


app = create_app()
