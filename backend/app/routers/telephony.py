"""Webhooks that Twilio calls for phone calls."""

import logging
from datetime import UTC, datetime
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from twilio.request_validator import RequestValidator
from twilio.twiml.voice_response import Connect, VoiceResponse

from purti_shared.stream_tokens import create_stream_token

from ..deps import AppSettings, Store

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/telephony")

# Twilio's final call statuses, as stored in calls.status.
_FINAL_STATUSES = {
    "completed": "completed",
    "busy": "busy",
    "no-answer": "no_answer",
    "failed": "failed",
    "canceled": "failed",
}


async def twilio_form(request: Request, settings: AppSettings) -> dict[str, str]:
    """Return the webhook's fields, after checking that Twilio really sent them."""
    if settings.twilio_auth_token is None or settings.internal_api_token is None:
        raise HTTPException(503, "Telephony is not configured")
    form = {key: str(value) for key, value in (await request.form()).items()}
    # Twilio signs the public URL, which differs from the one seen behind Railway's proxy.
    url = settings.public_api_url.rstrip("/") + request.url.path
    if request.url.query:
        url += f"?{request.url.query}"
    validator = RequestValidator(settings.twilio_auth_token.get_secret_value())
    if not validator.validate(url, form, request.headers.get("X-Twilio-Signature", "")):
        raise HTTPException(403, "Invalid signature")
    return form


TwilioForm = Annotated[dict[str, str], Depends(twilio_form)]


@router.post("/inbound")
async def inbound_call(form: TwilioForm, settings: AppSettings, store: Store) -> Response:
    """Connect an incoming call to the voice worker."""
    call_id = str(uuid4())
    caller = form.get("From", "")
    known = await store.fetch("elders", {"phone_e164": caller}, limit=1) if caller else None
    elder = known.rows[0] if known and known.rows else None
    await store.insert(
        "calls",
        {
            "id": call_id,
            "session_id": call_id,
            "elder_id": elder["id"] if elder else None,
            "channel": "phone_inbound",
            "caller_number": caller or None,
            "callee_number": form.get("To"),
            "external_attempt_id": form.get("CallSid"),
            "started_at": datetime.now(UTC).isoformat(),
        },
    )
    connect = Connect()
    stream = connect.stream(
        url=f"{settings.public_voice_ws_url.rstrip('/')}/ws/telephony/{call_id}"
    )
    # Twilio does not allow a query string here, so details travel as stream parameters.
    stream.parameter(name="token", value=create_stream_token(settings, call_id))
    if elder:
        stream.parameter(name="language", value=elder["preferred_language"])
    response = VoiceResponse()
    response.append(connect)
    return Response(str(response), media_type="application/xml")


@router.post("/status", status_code=204)
async def call_status(form: TwilioForm, store: Store) -> None:
    """Record how a call ended."""
    status = _FINAL_STATUSES.get(form.get("CallStatus", ""))
    if status and (call_sid := form.get("CallSid")):
        await store.update(
            "calls",
            {"external_attempt_id": call_sid},
            {"status": status, "ended_at": datetime.now(UTC).isoformat()},
        )
