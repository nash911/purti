"""WebSocket endpoints that carry the audio of browser and phone calls."""

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.serializers.base_serializer import FrameSerializer
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)

from purti_shared.config import Settings
from purti_shared.db import ResilientStore
from purti_shared.models import Language
from purti_shared.stream_tokens import is_valid_stream_token

from .browser_audio import BrowserSerializer
from .language import SUPPORTED
from .memory import visitor_elder
from .outbound import OutboundCalls
from .pipeline import BROWSER_AUDIO, PHONE_AUDIO
from .session import run_elder_call, run_outbound_call
from .state import Call

logger = logging.getLogger(__name__)
router = APIRouter()

_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
_HANDSHAKE_SECONDS = 10

# WebSocket close codes
_REJECTED = 1008
_BUSY = 1013


@router.websocket("/ws/voice/{session_id}")
async def browser_call(websocket: WebSocket, session_id: str, language: str = "kn-IN") -> None:
    settings: Settings = websocket.app.state.settings
    store: ResilientStore = websocket.app.state.store
    if websocket.headers.get("origin") not in settings.web_origins or not _SESSION_ID.fullmatch(
        session_id
    ):
        await websocket.close(_REJECTED)
        return
    await websocket.accept()
    async with _call_slot(websocket) as available:
        if not available:
            return
        call = Call(
            id=str(uuid4()),
            session_id=session_id,
            language=_supported(language),
            store=store,
            elder_id=await visitor_elder(store, settings, session_id),
        )
        await store.insert(
            "calls",
            {
                "id": call.id,
                "session_id": session_id,
                "elder_id": call.elder_id,
                "channel": "browser",
                "started_at": datetime.now(UTC).isoformat(),
            },
        )
        transport = _transport(websocket, BrowserSerializer(), settings)
        await run_elder_call(call, transport, BROWSER_AUDIO, settings, websocket.app.state.outbound)


@router.websocket("/ws/telephony/{call_id}")
async def phone_call(websocket: WebSocket, call_id: UUID) -> None:
    settings: Settings = websocket.app.state.settings
    store: ResilientStore = websocket.app.state.store
    await websocket.accept()
    try:
        async with asyncio.timeout(_HANDSHAKE_SECONDS):
            _, stream = await parse_telephony_websocket(websocket)
        parameters = stream["body"] or {}
        token = str(parameters.get("token", ""))
    except (TimeoutError, WebSocketDisconnect, ValueError, KeyError, TypeError):
        token = ""
    # Anyone can reach this address, so only accept streams our api has just set up.
    if not is_valid_stream_token(settings, str(call_id), token):
        logger.warning("Rejected a phone stream without a valid token")
        await _close(websocket, _REJECTED)
        return
    async with _call_slot(websocket) as available:
        if not available:
            return
        await store.update(
            "calls", {"id": str(call_id)}, {"external_interaction_id": stream["stream_id"]}
        )
        serializer = TwilioFrameSerializer(
            stream_sid=stream["stream_id"],
            call_sid=stream["call_id"],
            account_sid=settings.twilio_account_sid,
            auth_token=(
                settings.twilio_auth_token.get_secret_value()
                if settings.twilio_auth_token
                else None
            ),
        )
        transport = _transport(websocket, serializer, settings)
        outbound: OutboundCalls = websocket.app.state.outbound
        if parameters.get("kind") == "third_party":
            if errand := outbound.get(str(call_id)):
                await run_outbound_call(errand, outbound, transport, PHONE_AUDIO, settings)
            else:  # The elder hung up while it was ringing.
                await _close(websocket, _REJECTED)
            return
        call = Call(
            id=str(call_id),
            session_id=str(call_id),
            language=_supported(parameters.get("language")),
            store=store,
            elder_id=parameters.get("elder_id"),
        )
        await run_elder_call(call, transport, PHONE_AUDIO, settings, outbound)


def _transport(
    websocket: WebSocket, serializer: FrameSerializer, settings: Settings
) -> FastAPIWebsocketTransport:
    return FastAPIWebsocketTransport(
        websocket,
        FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            serializer=serializer,
            session_timeout=settings.max_call_seconds,
            allowed_origins=[],  # Each endpoint has already checked who is calling.
        ),
    )


@asynccontextmanager
async def _call_slot(websocket: WebSocket) -> AsyncIterator[bool]:
    """Yield whether there is room for another call, and hold a place while it runs."""
    state = websocket.app.state
    if state.active_calls >= state.settings.max_concurrent_calls:
        logger.warning("Turned a call away: %d are already active", state.active_calls)
        await _close(websocket, _BUSY)
        yield False
        return
    state.active_calls += 1
    try:
        yield True
    finally:
        state.active_calls -= 1


async def _close(websocket: WebSocket, code: int) -> None:
    try:
        await websocket.close(code)
    except RuntimeError:
        pass  # The other side has already gone.


def _supported(language: object) -> Language:
    return language if language in SUPPORTED else "kn-IN"
