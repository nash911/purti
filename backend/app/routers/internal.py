"""Endpoints that only the voice worker may use."""

import logging
import time
from collections import deque
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from ..deps import AppSettings, InternalRequest, Store
from ..services.telephony import (
    can_call_back,
    can_place_calls,
    is_reachable,
    masked,
    place_third_party_call,
    send_alert,
    third_party_window_is_open,
)

logger = logging.getLogger(__name__)

# Where a call's row has the number of the person Purti helps. Browser calls have none.
_THEIR_NUMBER = {"phone_inbound": "caller_number", "callback": "callee_number"}


def require_internal(internal: InternalRequest) -> None:
    if not internal:
        raise HTTPException(401, "Not allowed")


router = APIRouter(prefix="/internal", dependencies=[Depends(require_internal)])


class ForCall(BaseModel):
    """Has no phone number, and refuses unknown fields, so nobody can ask for one."""

    model_config = ConfigDict(extra="forbid")

    call_id: UUID


@router.post("/outbound-call")
async def outbound_call(
    body: ForCall, request: Request, settings: AppSettings, store: Store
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


@router.post("/emergency-alert", status_code=204)
async def emergency_alert(
    body: ForCall, request: Request, settings: AppSettings, store: Store
) -> None:
    """Send the pretend family alert to the person on this call, and to nobody else."""
    if not can_call_back(settings):
        raise HTTPException(503, "not_configured")
    call_id = str(body.call_id)
    found = await store.fetch("calls", {"id": call_id}, limit=1)
    call = found.rows[0] if found.rows else {}
    number = call.get(_THEIR_NUMBER.get(call.get("channel"), "")) or ""
    if not is_reachable(number):
        raise HTTPException(409, "no_number")
    if not request.app.state.alerts.allow({call_id: 1, number: 3, "all": 30}):
        raise HTTPException(429, "too_many_alerts")
    flags = await store.fetch(
        "emergency_flags", {"call_id": call_id}, order_by="created_at", desc=True, limit=1
    )
    evidence = flags.rows[0].get("evidence") if flags.rows else ""
    try:
        await send_alert(settings, number, evidence or "")
    except Exception as error:
        logger.error("Could not send an alert: %s", getattr(error, "code", type(error).__name__))
        raise HTTPException(502, "alert_failed") from None


def _count_call(recent: deque[float], limit: int) -> None:
    """Anyone can start a demo call, so cap how often that can ring a real phone."""
    now = time.monotonic()
    while recent and now - recent[0] > 3600:
        recent.popleft()
    if len(recent) >= limit:
        raise HTTPException(429, "too_many_calls")
    recent.append(now)
