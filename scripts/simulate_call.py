"""Hold a scripted conversation with a running voice worker, and time its replies.

Speaks with Bulbul in place of a real caller:

    poetry run python scripts/simulate_call.py                 # browser call
    poetry run python scripts/simulate_call.py --phone         # as Twilio would send it
    poetry run python scripts/simulate_call.py --barge-in      # talk over the first reply

Uses your Sarvam credits. `--phone` also needs the api running with the same .env.
"""

import argparse
import asyncio
import audioop
import base64
import io
import json
import time
import wave
from uuid import uuid4
from xml.etree import ElementTree

import httpx
import websockets
from twilio.request_validator import RequestValidator

from purti_shared.config import Settings
from purti_shared.sarvam_speech import synthesize

SCRIPT = [
    ("kn-IN", "ನನ್ನ ಪಿಂಚಣಿ ಬಂದಿಲ್ಲ, ಏನು ಮಾಡಬೇಕು?"),
    ("hi-IN", "जीवन प्रमाण पत्र क्या होता है?"),
    ("en-IN", "What does nominee mean in my insurance letter?"),
]
FRAME_SECONDS = 0.02
SPEECH_LEVEL = 300
CALL_SID = "CA" + "0" * 32  # Not a real call, so hanging it up does nothing.


class Line:
    """One end of a call, in either the browser's or Twilio's format."""

    def __init__(self, socket, phone: bool):
        self.socket, self.phone = socket, phone
        self.in_rate, self.out_rate = (8000, 8000) if phone else (16000, 24000)
        self.outgoing = bytearray()
        self.last_spoke = self.last_heard = 0.0
        self.first_heard: float | None = None
        self.first_spoke: float | None = None
        self.cleared_at: float | None = None

    async def send_forever(self) -> None:
        size = int(self.in_rate * FRAME_SECONDS) * 2
        due = time.monotonic()
        while True:
            chunk = bytes(self.outgoing[:size])
            del self.outgoing[:size]
            if audioop.rms(chunk, 2) > SPEECH_LEVEL:
                self.last_spoke = time.monotonic()
                self.first_spoke = self.first_spoke or self.last_spoke
            chunk = chunk.ljust(size, b"\0")
            if self.phone:
                payload = base64.b64encode(audioop.lin2ulaw(chunk, 2)).decode()
                message = {"event": "media", "streamSid": "MZtest", "media": {"payload": payload}}
                await self.socket.send(json.dumps(message))
            else:
                await self.socket.send(chunk)
            due += FRAME_SECONDS
            await asyncio.sleep(max(0, due - time.monotonic()))

    async def receive_forever(self) -> None:
        async for data in self.socket:
            message = json.loads(data) if isinstance(data, str) else {}
            if "clear" in (message.get("type"), message.get("event")):
                self.cleared_at = time.monotonic()
            elif message.get("type") == "transcript":
                print(f"    {message['speaker']:5} [{message['language']}] {message['text']}")
            elif isinstance(data, bytes):
                self._hear(data)
            elif message.get("event") == "media":
                self._hear(audioop.ulaw2lin(base64.b64decode(message["media"]["payload"]), 2))

    def _hear(self, pcm: bytes) -> None:
        if audioop.rms(pcm, 2) > SPEECH_LEVEL:
            self.last_heard = time.monotonic()
            self.first_heard = self.first_heard or self.last_heard

    def say(self, pcm: bytes) -> None:
        self.first_heard = self.first_spoke = self.cleared_at = None
        self.outgoing += pcm

    async def wait_for_reply(self) -> None:
        async with asyncio.timeout(25):
            while self.outgoing or self.first_heard is None or self.first_heard < self.last_spoke:
                if self.outgoing:
                    self.first_heard = None
                await asyncio.sleep(0.02)

    async def wait_for_quiet(self, seconds: float = 1.0) -> None:
        async with asyncio.timeout(40):
            while time.monotonic() - self.last_heard < seconds:
                await asyncio.sleep(0.02)


async def speech(settings: Settings, text: str, language, rate: int) -> bytes:
    with wave.open(io.BytesIO(await synthesize(settings, text, language))) as wav:
        pcm, source_rate = wav.readframes(wav.getnframes()), wav.getframerate()
    return audioop.ratecv(pcm, 2, 1, source_rate, rate, None)[0]


async def dial(settings: Settings, api: str) -> tuple[str, dict[str, str]]:
    """Call our api the way Twilio does, and return the audio stream it asks for."""
    form = {"CallSid": CALL_SID, "From": "+15005550006", "To": "+15005550001"}
    validator = RequestValidator(settings.twilio_auth_token.get_secret_value())
    signed_url = f"{settings.public_api_url}/telephony/inbound"
    signature = validator.compute_signature(signed_url, form)
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{api}/telephony/inbound", data=form, headers={"X-Twilio-Signature": signature}
        )
    response.raise_for_status()
    stream = ElementTree.fromstring(response.text).find("./Connect/Stream")
    return stream.get("url"), {item.get("name"): item.get("value") for item in stream}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="ws://localhost:8001")
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--origin", default="http://localhost:8080")
    parser.add_argument("--phone", action="store_true")
    parser.add_argument("--barge-in", action="store_true")
    options = parser.parse_args()
    settings = Settings()
    rate = 8000 if options.phone else 16000
    clips = await asyncio.gather(
        *(speech(settings, text, language, rate) for language, text in SCRIPT)
    )

    if options.phone:
        url, parameters = await dial(settings, options.api)
    else:
        url, parameters = f"{options.url}/ws/voice/{uuid4()}", {}
    async with websockets.connect(url, origin=options.origin) as socket:
        if options.phone:
            start = {"streamSid": "MZtest", "callSid": CALL_SID, "customParameters": parameters}
            await socket.send(json.dumps({"event": "connected", "protocol": "Call"}))
            await socket.send(json.dumps({"event": "start", "streamSid": "MZtest", "start": start}))
        line = Line(socket, options.phone)
        tasks = [
            asyncio.create_task(line.send_forever()),
            asyncio.create_task(line.receive_forever()),
        ]
        began = time.monotonic()
        try:
            await line.wait_for_reply()
            print(f"Greeting after {line.first_heard - began:.2f}s")
            await line.wait_for_quiet()
            if options.barge_in:
                line.say(clips[0])
                await line.wait_for_reply()
                await asyncio.sleep(1)
                line.say(clips[1])
                async with asyncio.timeout(10):
                    while line.cleared_at is None:
                        await asyncio.sleep(0.01)
                delay = line.cleared_at - line.first_spoke
                print(f"Stopped talking {delay:.2f}s after being interrupted")
                return
            for (language, _), clip in zip(SCRIPT, clips, strict=True):
                line.say(clip)
                await line.wait_for_reply()
                print(f"{language}: reply {line.first_heard - line.last_spoke:.2f}s after speech")
                await line.wait_for_quiet()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
