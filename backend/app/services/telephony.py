"""Places phone calls through Twilio."""

import asyncio
from datetime import datetime, time
from zoneinfo import ZoneInfo

from twilio.rest import Client
from twilio.twiml.voice_response import Connect, VoiceResponse

from purti_shared.config import Settings
from purti_shared.stream_tokens import create_stream_token

INDIA = ZoneInfo("Asia/Kolkata")
RING_SECONDS = 30


async def place_third_party_call(settings: Settings, call_id: str) -> str:
    """Call the one approved number and connect it to the voice worker. Returns Twilio's id.

    This takes no phone number on purpose: nothing the agent says can change who is called.
    """
    return await asyncio.to_thread(_create_call, settings, call_id)


def _create_call(settings: Settings, call_id: str) -> str:
    client = Client(settings.twilio_account_sid, settings.twilio_auth_token.get_secret_value())
    call = client.calls.create(
        to=settings.woz_third_party_number.get_secret_value(),
        from_=settings.purti_phone_number,
        twiml=stream_twiml(settings, call_id, kind="third_party"),
        timeout=RING_SECONDS,
        time_limit=settings.max_call_seconds,
        status_callback=f"{settings.public_api_url.rstrip('/')}/telephony/status",
    )
    return call.sid


def can_place_calls(settings: Settings) -> bool:
    return all(
        (
            settings.twilio_account_sid,
            settings.twilio_auth_token,
            settings.purti_phone_number,
            settings.woz_third_party_number,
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


def masked(number: str) -> str:
    return f"{number[:3]} ••••• ••{number[-3:]}"
