"""WebSocket endpoints that carry the audio of browser and phone calls."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.serializers.base_serializer import FrameSerializer
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from starlette.datastructures import State

from purti_shared.config import Settings
from purti_shared.db import ResilientStore
from purti_shared.models import Language
from purti_shared.stream_tokens import is_valid_stream_token

from .browser_audio import BrowserSerializer
from .language import OPENING, OPENING_TO_PLACES, SUPPORTED
from .link_codes import Keypad, PhoneSerializer
from .memory import count_forgotten, forget_elder, visitor_elder, what_is_remembered
from .opening import Openings
from .outbound import OutboundCalls
from .pipeline import BROWSER_AUDIO, PHONE_AUDIO, AudioFormat
from .recordings import Recorder, Recordings
from .session import run_elder_call, run_outbound_call
from .state import Call
from .visitors import (
    SESSION_ID,
    calls_of,
    end_browser_calls,
    is_on_the_phone,
    linked_phones,
    visitor_of,
)

logger = logging.getLogger(__name__)
router = APIRouter()

_HANDSHAKE_SECONDS = 10
_NAME_SECONDS = 3

# WebSocket close codes
_REJECTED = 1008
_BUSY = 1013
_ON_THE_PHONE = 4001
_TALKING_ELSEWHERE = 4002


@router.get("/visitors/{session_id}")
async def visitor(request: Request, response: Response, session_id: str) -> dict[str, str | bool]:
    """What the page needs to know about a browser. Its random session id is the only key."""
    elder_id = visitor_of(request, session_id)
    state = request.app.state
    (name, remembered), phones = await asyncio.gather(
        what_is_remembered(state.store, elder_id, session_id), linked_phones(state, session_id)
    )
    # The last call may still be saving.
    talking = any(call.transcript and not call.forget for call in calls_of(state, elder_id))
    response.headers["Cache-Control"] = "no-store"
    recorded = state.recordings is not None and state.settings.record_calls
    return {
        "name": name,
        "remembered": remembered or talking or bool(phones),
        "phone_linked": bool(phones),
        "recorded": recorded,
        "demo": state.settings.demo,
    }


@router.delete("/visitors/{session_id}", status_code=204)
async def forget_visitor(request: Request, session_id: str) -> None:
    state = request.app.state
    elders = {visitor_of(request, session_id)}
    elders |= await linked_phones(state, session_id)
    for call in [call for elder_id in elders for call in calls_of(state, elder_id)]:
        call.forget = True  # So that a call that is still saving adds nothing afterwards.
        call.name = ""
        call.transcript.clear()
        call.journal.clear()
        call.papers.clear()
        call.form = None
        call.facts.clear()
        call.paper_news = ""
    # First, because the links to the phones are gone after the rest, and then trying again
    # would no longer find their recordings.
    recordings: Recordings | None = state.recordings
    if recordings:
        try:
            for elder_id in elders:
                await recordings.delete_all(elder_id)
        except httpx.HTTPError as error:
            logger.warning("Could not delete recordings: %s", type(error).__name__)
            raise HTTPException(503, "Some recordings could not be deleted yet") from None
    store: ResilientStore = state.store
    for elder_id in elders:
        await forget_elder(store, elder_id, session_id)
    await count_forgotten(store, "button")


@router.post("/visitors/{session_id}/link-code")
async def link_code(request: Request, session_id: str) -> dict[str, str]:
    """A code to type on the phone, so that the page shows that call."""
    visitor_of(request, session_id)
    if not request.app.state.code_limits.allow({session_id: 20, "": 1000}):
        raise HTTPException(429, "Please try again in an hour.")
    return {"code": request.app.state.link_codes.issue(session_id)}


@router.websocket("/ws/panel/{session_id}")
async def panel(websocket: WebSocket, session_id: str) -> None:
    """Everything that happens for this visitor, as it happens."""
    state = websocket.app.state
    origin = websocket.headers.get("origin")
    if origin not in state.settings.web_origins or not SESSION_ID.fullmatch(session_id):
        await websocket.close(_REJECTED)
        return
    await websocket.accept()
    await state.panels.serve(session_id, websocket)


@router.websocket("/ws/voice/{session_id}")
async def browser_call(websocket: WebSocket, session_id: str, language: str = "kn-IN") -> None:
    settings: Settings = websocket.app.state.settings
    store: ResilientStore = websocket.app.state.store
    if websocket.headers.get("origin") not in settings.web_origins or not SESSION_ID.fullmatch(
        session_id
    ):
        await websocket.close(_REJECTED)
        return
    await websocket.accept()
    async with _call_slot(websocket) as available:
        if not available:
            return
        name = await _typed_name(websocket)
        if is_on_the_phone(websocket.app.state, session_id):
            await _close(websocket, _ON_THE_PHONE)
            return
        call = Call(
            id=str(uuid4()),
            session_id=session_id,
            language=_supported(language),
            store=store,
            panels=websocket.app.state.panels,
            move_away=partial(_close, websocket, _TALKING_ELSEWHERE),
        )
        started_at = datetime.now(UTC).isoformat()
        serializer, state = BrowserSerializer(), websocket.app.state
        opening = await state.openings.say(call, websocket, serializer, BROWSER_AUDIO, OPENING)
        opened = time.monotonic()
        call.elder_id = await visitor_elder(store, settings, session_id, name)
        # Writes stay in order, so this one is saved before anything that refers to it.
        call.save(
            store.insert(
                "calls",
                {
                    "id": call.id,
                    "session_id": session_id,
                    "elder_id": call.elder_id,
                    "channel": "browser",
                    "started_at": started_at,
                },
            )
        )
        transport = _transport(websocket, serializer, settings)
        recorder = await _recorder(state, call, BROWSER_AUDIO, opening, opened)
        state.elder_calls[call.id] = call
        await end_browser_calls(state, call)
        try:
            await run_elder_call(
                call, transport, BROWSER_AUDIO, settings, state.outbound, recorder=recorder
            )
        finally:
            del state.elder_calls[call.id]


async def _recorder(
    state: State, call: Call, audio: AudioFormat, opening: bytes, opened: float
) -> Recorder | None:
    """Recordings are kept per elder, so that they can be deleted when one asks for that."""
    recordings: Recordings | None = state.recordings
    if recordings is None or not call.elder_id:  # They hide their number.
        return None
    call.delete_recordings = partial(recordings.delete_all, call.elder_id)
    if not state.settings.record_calls:
        return None
    recorder = Recorder(call, recordings)
    await recorder.begin(opening, audio.output_rate, opened)
    return recorder


async def _typed_name(websocket: WebSocket) -> str:
    """The page's first message carries the name, since addresses end up in logs."""
    try:
        async with asyncio.timeout(_NAME_SECONDS):
            first = await websocket.receive()
        return str(json.loads(first["text"])["name"])
    except (TimeoutError, KeyError, TypeError, ValueError):
        return ""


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
        stream_id = {"external_interaction_id": stream["stream_id"]}
        serializer = PhoneSerializer(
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
        openings: Openings = websocket.app.state.openings
        if parameters.get("kind") == "third_party":
            if errand := outbound.get(str(call_id)):
                line = errand.prepare_line()
                opening = await openings.say(
                    line, websocket, serializer, PHONE_AUDIO, OPENING_TO_PLACES
                )
                opened = time.monotonic()
                line.save(store.update("calls", {"id": line.id}, stream_id))
                recorder = await _recorder(websocket.app.state, line, PHONE_AUDIO, opening, opened)
                await run_outbound_call(
                    errand, outbound, transport, PHONE_AUDIO, settings, recorder=recorder
                )
            else:  # The elder hung up while it was ringing.
                await _close(websocket, _REJECTED)
            return
        call = Call(
            id=str(call_id),
            session_id=str(call_id),
            language=_supported(parameters.get("language")),
            store=store,
            elder_id=parameters.get("elder_id"),
            panels=websocket.app.state.panels,
            by_phone=True,
        )
        opening = await openings.say(call, websocket, serializer, PHONE_AUDIO, OPENING)
        opened = time.monotonic()
        call.save(store.update("calls", {"id": call.id}, stream_id))
        state = websocket.app.state
        if SESSION_ID.fullmatch(session_id := parameters.get("session_id", "")):
            # They asked on the page to be called, so this is the same person.
            call.session_id = session_id
            call.elder_id = await visitor_elder(store, settings, session_id)
            await store.update("calls", {"id": call.id}, {"elder_id": call.elder_id})
        else:
            serializer.keypad = Keypad(
                call, state.link_codes, partial(end_browser_calls, state, call)
            )
        recorder = await _recorder(state, call, PHONE_AUDIO, opening, opened)
        state.elder_calls[call.id] = call
        await end_browser_calls(state, call)
        try:
            await run_elder_call(
                call, transport, PHONE_AUDIO, settings, outbound, recorder=recorder
            )
        finally:
            del state.elder_calls[call.id]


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
