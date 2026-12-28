"""Purti's first words, ready before anyone calls.

Connecting to the database and the speech services takes a few seconds, or longer after a quiet
spell. Silence that long makes people hang up. So the first words are synthesised when the worker
starts, and played as soon as a line opens, while everything else gets ready behind them.
"""

import asyncio
import io
import logging
import wave

import numpy as np
from fastapi import WebSocket
from pipecat.audio.utils import create_file_resampler
from pipecat.clocks.system_clock import SystemClock
from pipecat.frames.frames import OutputAudioRawFrame
from pipecat.processors.frame_processor import FrameProcessorSetup
from pipecat.serializers.base_serializer import FrameSerializer
from pipecat.utils.asyncio.task_manager import TaskManager

from purti_shared.config import Settings
from purti_shared.models import Language
from purti_shared.sarvam_speech import synthesize

from .language import OPENING, OPENING_TO_PLACES
from .pipeline import BROWSER_AUDIO, PHONE_AUDIO, AudioFormat
from .state import Call

logger = logging.getLogger(__name__)

_ATTEMPTS = 5
_FRAME_SECONDS = 0.1
_QUIETEST_SPEECH = 300  # Of 32768. Bulbul adds silence around what it says.


class Openings:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._audio: dict[tuple[str, int], bytes] = {}

    async def prepare(self) -> None:
        phrases = [
            (text, lang) for said in (OPENING, OPENING_TO_PLACES) for lang, text in said.items()
        ]
        await asyncio.gather(*(self._prepare(text, language) for text, language in phrases))

    async def _prepare(self, text: str, language: Language) -> None:
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                audio, rate = _samples(await synthesize(self._settings, text, language))
                for wanted in {BROWSER_AUDIO.output_rate, PHONE_AUDIO.output_rate}:
                    resampled = await create_file_resampler().resample(audio, rate, wanted)
                    self._audio[text, wanted] = resampled
                return
            except Exception as error:
                logger.warning("Could not prepare the first words: %s", type(error).__name__)
                await asyncio.sleep(2**attempt)

    async def say(
        self,
        call: Call,
        websocket: WebSocket,
        serializer: FrameSerializer,
        audio: AudioFormat,
        phrases: dict[Language, str],
    ) -> bytes:
        """Start the call. If this cannot be done, Purti says it later, with its first reply."""
        text, rate = phrases[call.language], audio.output_rate
        if not (sound := self._audio.get((text, rate))):
            return b""
        size = int(rate * _FRAME_SECONDS) * 2
        try:
            await serializer.setup(
                FrameProcessorSetup(
                    clock=SystemClock(),
                    task_manager=TaskManager(),
                    pipeline_worker=None,
                    audio_in_sample_rate=audio.input_rate,
                    audio_out_sample_rate=rate,
                )
            )
            for start in range(0, len(sound), size):
                frame = OutputAudioRawFrame(sound[start : start + size], rate, 1)
                for message in await serializer.serialize(frame):
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)
        except Exception as error:  # Usually they have hung up, which the call will notice.
            logger.info("Could not play the first words: %s", type(error).__name__)
            return b""
        call.opening = text
        return sound


def _samples(wav: bytes) -> tuple[bytes, int]:
    with wave.open(io.BytesIO(wav)) as file:
        rate = file.getframerate()
        samples = np.frombuffer(file.readframes(file.getnframes()), dtype=np.int16)
    loud = np.flatnonzero(np.abs(samples.astype(np.int32)) > _QUIETEST_SPEECH)
    if not loud.size:
        raise ValueError("Nothing can be heard")
    margin = rate // 20
    return samples[max(0, loud[0] - margin) : loud[-1] + margin].tobytes(), rate
