"""Webhooks that Twilio calls for phone calls."""

import logging
import re
from datetime import UTC, datetime
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from twilio.request_validator import RequestValidator

from purti_shared.db import ResilientStore, Row

from ..deps import AppSettings, Store
from ..services.telephony import stream_twiml

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/telephony")

_PHONE_NUMBER = re.compile(r"\+[1-9]\d{7,14}")
# What Twilio sends when the caller hides their number. Many people share these, so they must
# never be linked to one person's memories.
_WITHHELD_NUMBERS = {"+266696687", "+86282452253", "+7378742833", "+2562533", "+8656696"}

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
    elder = await _elder_with_number(store, caller)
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
    details = {"elder_id": elder["id"], "language": elder["preferred_language"]} if elder else {}
    twiml = stream_twiml(settings, call_id, kind="elder", **details)
    return Response(twiml, media_type="application/xml")


async def _elder_with_number(store: ResilientStore, number: str) -> Row | None:
    """Find the caller's profile, or start one so Purti can remember them next time."""
    if number in _WITHHELD_NUMBERS or not _PHONE_NUMBER.fullmatch(number):
        return None
    known = await store.fetch("elders", {"phone_e164": number}, limit=1)
    if known.rows:
        return known.rows[0]
    if known.source == "memory":
        return None  # The database is down, so this could be someone we already know.
    return await store.insert(
        "elders", {"phone_e164": number, "full_name": "", "preferred_language": "kn-IN"}
    )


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
