"""Lets a visitor get a call from Purti, or scan a code to call it. The agent uses neither."""

import io
import logging
from datetime import UTC, datetime
from typing import Annotated
from uuid import uuid4

import phonenumbers
import segno
from fastapi import APIRouter, HTTPException, Request, Response
from phonenumbers import NumberParseException, PhoneNumberFormat, PhoneNumberType
from pydantic import BaseModel, ConfigDict, StringConstraints

from purti_shared.config import Settings
from purti_shared.models import Language

from ..deps import AppSettings, Store
from ..services.telephony import can_call_back, masked, place_judge_callback

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")

# In an hour. The one for an address is looser, because an office can share it.
_MOST_PER_VISITOR = _MOST_PER_NUMBER = 3
_MOST_PER_ADDRESS = 10
_MOST_IN_ALL = 60

# Leaves out numbers that cost extra to call.
_ORDINARY = (
    PhoneNumberType.MOBILE,
    PhoneNumberType.FIXED_LINE,
    PhoneNumberType.FIXED_LINE_OR_MOBILE,
)


class CallbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone: Annotated[str, StringConstraints(max_length=40)]
    session_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{8,64}$")]
    language: Language = "kn-IN"


@router.post("/callback", status_code=202)
async def call_me(
    body: CallbackRequest, request: Request, settings: AppSettings, store: Store
) -> dict[str, str]:
    """Call the visitor on the number they typed, at any hour."""
    if not can_call_back(settings):
        raise HTTPException(503, "Purti cannot make calls right now.")
    number = _checked(body.phone, settings)
    limits = {
        f"visitor {body.session_id}": _MOST_PER_VISITOR,
        f"number {number}": _MOST_PER_NUMBER,
        f"address {_address(request)}": _MOST_PER_ADDRESS,
        "all": _MOST_IN_ALL,
    }
    if not request.app.state.callbacks.allow(limits):
        raise HTTPException(429, "That is a lot of calls. Please try again in an hour.")

    call_id = str(uuid4())
    await store.insert(
        "calls",
        {
            "id": call_id,
            "session_id": body.session_id,
            "channel": "callback",
            "direction": "outbound",
            "callee_number": number,
            "started_at": datetime.now(UTC).isoformat(),
        },
    )
    try:
        call_sid = await place_judge_callback(
            settings, call_id, number, body.session_id, body.language
        )
    except Exception as error:
        # Twilio's error text can include the number, so log only what kind it was.
        logger.error("Could not call back: %s", getattr(error, "code", type(error).__name__))
        await store.update("calls", {"id": call_id}, {"status": "failed"})
        raise HTTPException(502, "That number could not be called. Please check it.") from None
    await store.update("calls", {"id": call_id}, {"external_attempt_id": call_sid})
    return {"number": masked(number)}


def _checked(phone: str, settings: Settings) -> str:
    codes = settings.callback_country_codes
    region = phonenumbers.region_code_for_country_code(codes[0]) if codes else None
    try:
        number = phonenumbers.parse(phone, region)
    except NumberParseException:
        raise HTTPException(422, "Please check the phone number.") from None
    if number.country_code not in codes:
        allowed = " or ".join(f"+{code}" for code in codes)
        raise HTTPException(422, f"Purti can only call numbers that start with {allowed}.")
    if (
        not phonenumbers.is_valid_number(number)
        or phonenumbers.number_type(number) not in _ORDINARY
    ):
        raise HTTPException(422, "Please check the phone number.")
    return phonenumbers.format_number(number, PhoneNumberFormat.E164)


def _address(request: Request) -> str:
    """Railway's proxy reports where a request came from in this header."""
    return request.headers.get("X-Real-IP") or (request.client.host if request.client else "")


@router.get("/qr")
async def qr_code(settings: AppSettings) -> Response:
    """A picture that opens a phone's calling app with Purti's number filled in."""
    if not settings.purti_phone_number:
        raise HTTPException(503, "Purti has no phone number yet")
    picture = io.BytesIO()
    segno.make(f"tel:{settings.purti_phone_number}", error="m", micro=False).save(
        picture, kind="svg", scale=8, border=4, light="#fff"
    )
    headers = {"Cache-Control": "public, max-age=3600"}
    return Response(picture.getvalue(), media_type="image/svg+xml", headers=headers)
