"""Keeps the sound of calls in private Supabase storage, if RECORD_CALLS is on."""

import asyncio
import io
import logging
import time
import wave

import httpx
from pipecat.audio.utils import create_stream_resampler, interleave_stereo_audio
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    OutputAudioRawFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from purti_shared.config import Settings

from .state import Call

logger = logging.getLogger(__name__)

BUCKET = "call-recordings"
_SAMPLE_RATE = 24000  # As clear as Purti's voice is made.
_PART_SECONDS = 60  # Short parts keep files small, and little is lost if a call breaks off.
_PART_BYTES = _SAMPLE_RATE * 2 * _PART_SECONDS
_JITTER_BYTES = _SAMPLE_RATE * 2 // 5  # A smaller gap in the audio sent is not a pause.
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


class Recorder(FrameProcessor):
    """Records the other person on the left and Purti on the right, after the transport output.

    Pipecat's own recorder adds silence whenever the caller's audio arrives late, which leaves
    gaps inside words. Browsers and Twilio send every moment of sound, only sometimes late, so
    here it is simply joined up. Purti's audio is placed at the time it was played.
    """

    def __init__(self, call: Call, recordings: Recordings):
        super().__init__()
        self._call, self._recordings = call, recordings
        self._caller, self._purti = bytearray(), bytearray()
        self._resample_caller, self._resample_purti = (
            create_stream_resampler(),
            create_stream_resampler(),
        )
        self._started: float | None = None
        self._saved_bytes = self._parts = 0

    async def begin(self, opening: bytes, sample_rate: int, at: float) -> None:
        """What Purti said before the pipeline ran. The caller's sound waits in line meanwhile."""
        if opening:
            self._started = at
            self._purti.extend(
                await self._resample_purti.resample(opening, sample_rate, _SAMPLE_RATE)
            )

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            audio = await self._resample_caller.resample(
                frame.audio, frame.sample_rate, _SAMPLE_RATE
            )
            if self._started is None:
                self._started = time.monotonic()
            self._caller.extend(audio)
            if len(self._caller) >= _PART_BYTES:
                self._save_part(_PART_BYTES)
        elif isinstance(frame, OutputAudioRawFrame) and self._started is not None:
            audio = await self._resample_purti.resample(
                frame.audio, frame.sample_rate, _SAMPLE_RATE
            )
            now = int((time.monotonic() - self._started) * _SAMPLE_RATE) * 2 - self._saved_bytes
            if now - len(self._purti) > _JITTER_BYTES:
                self._purti.extend(bytes(now - len(self._purti)))
            self._purti.extend(audio)
        elif isinstance(frame, EndFrame | CancelFrame):
            self._save_the_rest()
        await self.push_frame(frame, direction)

    async def cleanup(self) -> None:
        self._save_the_rest()
        await super().cleanup()

    def _save_the_rest(self) -> None:
        while self._caller or self._purti:
            self._save_part(min(_PART_BYTES, max(len(self._caller), len(self._purti))))

    def _save_part(self, size: int) -> None:
        sides = [bytes(side[:size]).ljust(size, b"\0") for side in (self._caller, self._purti)]
        del self._caller[:size], self._purti[:size]
        self._saved_bytes += size
        self._parts += 1
        path = f"{self._call.elder_id}/{self._call.id}-{self._parts:02}.wav"
        audio = interleave_stereo_audio(*sides)
        self._call.save(_save(self._call, self._recordings, path, _wav(audio, _SAMPLE_RATE, 2)))


def _is_forgotten(call: Call) -> bool:
    # A call to a place belongs to the elder it is made for.
    return call.forget or (call.other_line is not None and call.other_line.forget)


async def _save(call: Call, recordings: Recordings, path: str, audio: bytes) -> None:
    for attempt in range(1, _ATTEMPTS + 1):
        if _is_forgotten(call):
            return
        try:
            await recordings.save(path, audio)
            break
        except httpx.HTTPError as error:
            logger.warning("Could not save a recording: %s", type(error).__name__)
            await asyncio.sleep(attempt)
    if _is_forgotten(call):  # They asked during the upload.
        await recordings.delete_all(call.elder_id)


def _wav(audio: bytes, sample_rate: int, channels: int) -> bytes:
    file = io.BytesIO()
    with wave.open(file, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(audio)
    return file.getvalue()
