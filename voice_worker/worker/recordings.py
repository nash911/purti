"""Keeps the sound of browser calls in private Supabase storage, if RECORD_CALLS is on."""

import asyncio
import io
import logging
import wave

import httpx
from pipecat.processors.audio.audio_buffer_processor import AudioBufferProcessor

from purti_shared.config import Settings

from .state import Call

logger = logging.getLogger(__name__)

BUCKET = "call-recordings"
_SAMPLE_RATE = 16000
_PART_SECONDS = 60  # Short parts keep files small, and little is lost if a call breaks off.
_ATTEMPTS = 3


class Recordings:
    def __init__(self, url: str, key: str):
        self._url = f"{url.rstrip('/')}/storage/v1/object"
        self._headers = {"apikey": key, "Authorization": f"Bearer {key}"}

    async def save(self, path: str, audio: bytes) -> None:
        headers = {"Content-Type": "audio/wav", "x-upsert": "true"}
        await self._request("POST", f"/{BUCKET}/{path}", content=audio, headers=headers)

    async def delete_all(self, elder_id: str) -> None:
        while True:
            search = {"prefix": elder_id, "limit": 100}
            found = (await self._request("POST", f"/list/{BUCKET}", json=search)).json()
            if not found:
                return
            paths = [f"{elder_id}/{file['name']}" for file in found]
            await self._request("DELETE", f"/{BUCKET}", json={"prefixes": paths})

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        async with httpx.AsyncClient(headers=self._headers, timeout=20) as client:
            response = await client.request(method, self._url + path, **kwargs)
        return response.raise_for_status()


def create_recordings(settings: Settings) -> Recordings | None:
    if not settings.supabase_url or settings.supabase_service_role_key is None:
        return None
    return Recordings(settings.supabase_url, settings.supabase_service_role_key.get_secret_value())


def build_recorder(call: Call, recordings: Recordings) -> AudioBufferProcessor:
    """Record the caller on the left and Purti on the right. Goes after the transport output."""
    recorder = AudioBufferProcessor(
        sample_rate=_SAMPLE_RATE,
        num_channels=2,
        buffer_size=_SAMPLE_RATE * 2 * _PART_SECONDS,
        auto_start_recording=True,
    )
    parts = 0

    @recorder.event_handler("on_audio_data")
    async def on_audio(_recorder, audio: bytes, sample_rate: int, channels: int) -> None:
        nonlocal parts
        parts += 1
        path = f"{call.elder_id}/{call.id}-{parts:02}.wav"
        call.save(_save(call, recordings, path, _wav(audio, sample_rate, channels)))

    return recorder


async def _save(call: Call, recordings: Recordings, path: str, audio: bytes) -> None:
    for attempt in range(1, _ATTEMPTS + 1):
        if call.forget:
            return
        try:
            await recordings.save(path, audio)
            break
        except httpx.HTTPError as error:
            logger.warning("Could not save a recording: %s", type(error).__name__)
            await asyncio.sleep(attempt)
    if call.forget:  # They asked during the upload.
        await recordings.delete_all(call.elder_id)


def _wav(audio: bytes, sample_rate: int, channels: int) -> bytes:
    file = io.BytesIO()
    with wave.open(file, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(audio)
    return file.getvalue()
