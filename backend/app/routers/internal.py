"""Endpoints that only the voice worker may use."""

import logging
import time
from collections import deque
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from ..deps import AppSettings, InternalRequest, Store
from ..services.telephony import (
    can_place_calls,
    masked,
    place_third_party_call,
    third_party_window_is_open,
)

logger = logging.getLogger(__name__)


def require_internal(internal: InternalRequest) -> None:
    if not internal:
        raise HTTPException(401, "Not allowed")


router = APIRouter(prefix="/internal", dependencies=[Depends(require_internal)])


class OutboundCallRequest(BaseModel):
    """Has no phone number, and refuses unknown fields, so nobody can ask for one."""

    model_config = ConfigDict(extra="forbid")

    call_id: UUID


@router.post("/outbound-call")
async def outbound_call(
    body: OutboundCallRequest, request: Request, settings: AppSettings, store: Store
) -> dict[str, str]:
    """Call the third party for a `calls` row that the voice worker has already created."""
    if not can_place_calls(settings):
        raise HTTPException(503, "not_configured")
    if not third_party_window_is_open(settings):
        raise HTTPException(409, "outside_window")
    _count_call(request.app.state.third_party_calls, settings.max_third_party_calls_per_hour)

    call_id = str(body.call_id)
    try:
        call_sid = await place_third_party_call(settings, call_id)
    except Exception as error:
        # Twilio's error text can include the number, so log only what kind it was.
        logger.error("Could not place a call: %s", getattr(error, "code", type(error).__name__))
        raise HTTPException(502, "call_failed") from None
    number = masked(settings.woz_third_party_number.get_secret_value())
    await store.update(
        "calls",
        {"id": call_id},
        {"external_attempt_id": call_sid, "outbound_display_number": number},
    )
    return {"number": number}


def _count_call(recent: deque[float], limit: int) -> None:
    """Anyone can start a demo call, so cap how often that can ring a real phone."""
    now = time.monotonic()
    while recent and now - recent[0] > 3600:
        recent.popleft()
    if len(recent) >= limit:
        raise HTTPException(429, "too_many_calls")
    recent.append(now)
