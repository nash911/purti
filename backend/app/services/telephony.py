"""Places phone calls through Twilio."""

import asyncio
import re
from datetime import datetime, time
from zoneinfo import ZoneInfo

from twilio.rest import Client
from twilio.twiml.voice_response import Connect, VoiceResponse

from purti_shared.config import Settings
from purti_shared.stream_tokens import create_stream_token

INDIA = ZoneInfo("Asia/Kolkata")
RING_SECONDS = 30

_PHONE_NUMBER = re.compile(r"\+[1-9]\d{7,14}")
# What Twilio sends when the caller hides their number. Many people share these, so they must
# never be linked to one person's memories.
_WITHHELD_NUMBERS = {"+266696687", "+86282452253", "+7378742833", "+2562533", "+8656696"}


async def place_third_party_call(settings: Settings, call_id: str) -> str:
    """Call the one approved number and connect it to the voice worker. Returns Twilio's id.

    This takes no phone number on purpose: nothing the agent says can change who is called.
    """
    number = settings.woz_third_party_number.get_secret_value()
    return await asyncio.to_thread(_create_call, settings, call_id, number, kind="third_party")


async def place_judge_callback(
    settings: Settings, call_id: str, number: str, session_id: str, language: str
) -> str:
    """Call a visitor who asked for it on the page. Returns Twilio's id.

    Only the public callback endpoint uses this. The agent has no way to reach it.
    """
    return await asyncio.to_thread(
        _create_call,
        settings,
        call_id,
        number,
        kind="elder",
        session_id=session_id,
        language=language,
    )


async def send_alert(settings: Settings, number: str, evidence: str) -> None:
    """Show a caller, on their own phone, what their family would be told."""
    quote = f' They said: "{evidence[:160]}"' if evidence else ""
    text = (
        "SIMULATED ALERT from the Purti demo. No real family member was contacted. In the real "
        f"product, your family would now hear that you may need help.{quote}"
    )
    client = _client(settings)
    await asyncio.to_thread(
        client.messages.create, to=number, from_=settings.purti_phone_number, body=text
    )


def _client(settings: Settings) -> Client:
    return Client(settings.twilio_account_sid, settings.twilio_auth_token.get_secret_value())


def _create_call(settings: Settings, call_id: str, number: str, **parameters: str) -> str:
    call = _client(settings).calls.create(
        to=number,
        from_=settings.purti_phone_number,
        twiml=stream_twiml(settings, call_id, **parameters),
        timeout=RING_SECONDS,
        time_limit=settings.max_call_seconds,
        status_callback=f"{settings.public_api_url.rstrip('/')}/telephony/status",
    )
    return call.sid


def can_place_calls(settings: Settings) -> bool:
    return can_call_back(settings) and settings.woz_third_party_number is not None


def can_call_back(settings: Settings) -> bool:
    return all(
        (
            settings.twilio_account_sid,
            settings.twilio_auth_token,
            settings.purti_phone_number,
            settings.internal_api_token,
        )
    )


def stream_twiml(settings: Settings, call_id: str, **parameters: str) -> str:
    """Instructions that connect a call's audio to the voice worker."""
    connect = Connect()
    stream = connect.stream(
        url=f"{settings.public_voice_ws_url.rstrip('/')}/ws/telephony/{call_id}"
    )
    # Twilio does not allow a query string here, so details travel as stream parameters.
    stream.parameter(name="token", value=create_stream_token(settings, call_id))
    for name, value in parameters.items():
        stream.parameter(name=name, value=value)
    response = VoiceResponse()
    response.append(connect)
    return str(response)


def third_party_window_is_open(settings: Settings, now: datetime | None = None) -> bool:
    if not settings.third_party_window_enforced:
        return True
    current = (now or datetime.now(INDIA)).astimezone(INDIA).time()
    start, end = settings.demo_window_start_ist, settings.demo_window_end_ist
    if end == time(0, 0):
        return current >= start
    if start <= end:
        return start <= current < end
    return current >= start or current < end


def is_reachable(number: str) -> bool:
    """Whether this is one person's real number."""
    return number not in _WITHHELD_NUMBERS and bool(_PHONE_NUMBER.fullmatch(number))


def masked(number: str) -> str:
    return f"{number[:3]} ••••• ••{number[-3:]}"
