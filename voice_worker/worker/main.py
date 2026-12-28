"""Purti voice worker: runs the voice agent for browser and phone calls."""

import asyncio
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger as pipecat_logger

from purti_shared.config import Settings, get_settings
from purti_shared.db import ResilientStore, create_store
from purti_shared.limits import HourlyLimits

from .calls import router
from .link_codes import LinkCodes
from .notices import router as notices
from .opening import Openings
from .outbound import OutboundCalls
from .panel import Panels
from .recordings import create_recordings


def create_app(settings: Settings | None = None, store: ResilientStore | None = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level.upper())
    # These log every request, which buries what matters.
    for name in ("httpx", "LiteLLM"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # Pipecat's debug logs contain what people say, so never go below INFO.
    pipecat_logger.remove()
    pipecat_logger.add(sys.stderr, level="INFO")
    store = store or create_store(settings)
    openings = Openings(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await store.start()
        preparing = asyncio.create_task(openings.prepare())
        yield
        preparing.cancel()
        await store.stop()

    app = FastAPI(title="Purti voice worker", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.store = store
    app.state.active_calls = 0
    app.state.elder_calls = {}
    app.state.panels = Panels()
    app.state.notice_limits = HourlyLimits()
    app.state.code_limits = HourlyLimits()
    app.state.link_codes = LinkCodes()
    app.state.recordings = create_recordings(settings)
    app.state.openings = openings
    app.state.outbound = OutboundCalls(settings)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.web_origins,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type"],
    )
    app.include_router(router)
    app.include_router(notices)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "voice-worker"}

    return app


app = create_app()
