"""Tells the caller's own words from everything else the microphone picks up.

Other people in the room, a television and Purti's own voice are all written down as if the caller
had said them. The caller is the one close to the microphone, and their loudness stays much the
same during a call. So words at that level always pass, at once. Only fainter ones, and the first
ones of a call, are checked for whether they were meant for Purti.
"""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable

import numpy as np
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

logger = logging.getLogger(__name__)

# In decibels below the caller's usual loudness. One person varied by up to 13 during a long call.
FAINT = 8.0
FAR_AWAY = 15.0
_SILENCE = -90.0
_SECONDS_KEPT = 60
_BEFORE_SPEECH = 0.5  # Speech recognition notices a phrase a little after it starts.
_PHRASES_REMEMBERED = 10
_WINDOW_SECONDS = 0.3  # Longer than the gaps inside a word.
_ECHO_LASTS = 1.0
_OPENING_LASTS = 2.0


def loudness(audio: bytes) -> float:
    """In decibels, where 0 is the loudest possible."""
    samples = np.frombuffer(audio, dtype=np.int16).astype(np.float32)
    if not samples.size:
        return _SILENCE
    return max(_SILENCE, 20 * float(np.log10(max(1.0, np.sqrt(np.mean(samples**2))) / 32768)))


class CallerVoice:
    """How loud the caller usually is, learned from the words that were taken as theirs."""

    def __init__(self) -> None:
        self._phrases: deque[float] = deque(maxlen=_PHRASES_REMEMBERED)

    @property
    def level(self) -> float | None:
        return float(np.percentile(self._phrases, 75)) if self._phrases else None

    def learn(self, phrase: float) -> None:
        self._phrases.append(phrase)

    def below(self, sound: float) -> float | None:
        """How much fainter a sound is than the caller. None if that is not known yet."""
        return None if self.level is None else self.level - sound


class CallerVAD(SileroVADAnalyzer):
    """Hears no speech in voices far away, so they neither interrupt Purti nor delay its reply."""

    def __init__(self, voice: CallerVoice, params: VADParams):
        super().__init__(params=params)
        self._voice = voice
        self._recent: deque[float] = deque()

    def voice_confidence(self, buffer: bytes) -> float:
        confidence = super().voice_confidence(buffer)
        window = len(buffer) / 2 / self.sample_rate
        self._recent.append(loudness(buffer))
        while len(self._recent) * window > _WINDOW_SECONDS:
            self._recent.popleft()
        below = self._voice.below(max(self._recent, default=_SILENCE))
        return 0.0 if below is not None and below >= FAR_AWAY else confidence


# Given the words, how much fainter than the caller they were, and how long Purti had been speaking
# when they began, or None if it was silent.
Judge = Callable[[str, float | None, float | None], Awaitable[str]]

_Heard = tuple[TranscriptionFrame, float, float | None]


class Attention(FrameProcessor):
    """Sits after speech recognition and passes on only the caller's words."""

    def __init__(self, voice: CallerVoice):
        super().__init__()
        self._voice = voice
        # Returns the words to keep, or "". Set by the call. Without it, everything passes.
        self.judge: Judge | None = None
        self._sound: deque[tuple[float, float]] = deque()
        self._phrase_began = 0.0
        # The loudness of the last whole phrase. Its words come when the next may have begun.
        self._phrase: tuple[float, float | None] | None = None
        self._agent_is_speaking = False
        self._agent_started = self._agent_stopped = float("-inf")
        self._over_agent: float | None = None
        self._waiting: asyncio.Queue[_Heard] = asyncio.Queue()
        self._judging: asyncio.Task | None = None

    def agent_has_spoken(self) -> None:
        """Purti's first words were played before the pipeline ran, so it did not see them."""
        self._agent_started = time.monotonic()
        self._agent_stopped = self._agent_started + _OPENING_LASTS

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        now = time.monotonic()
        if isinstance(frame, InputAudioRawFrame):
            self._sound.append((now, loudness(frame.audio)))
            while self._sound[0][0] < now - _SECONDS_KEPT:
                self._sound.popleft()
        elif isinstance(frame, BotStartedSpeakingFrame):
            if not self._agent_can_be_heard(now):
                self._agent_started = now
            self._agent_is_speaking = True
            if self._over_agent is None:
                self._over_agent = 0.0  # They may have begun together.
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._agent_is_speaking, self._agent_stopped = False, now
        elif isinstance(frame, ProposedUserStartedSpeakingFrame):
            self._phrase_began = now
            self._over_agent = now - self._agent_started if self._agent_can_be_heard(now) else None
        elif isinstance(frame, ProposedUserStoppedSpeakingFrame):
            self._phrase = (self._how_loud(now), self._over_agent)
        elif isinstance(frame, TranscriptionFrame) and self.judge:
            # Judged on the side, so that sound goes on to the next stage in the meantime.
            loud, over_agent = self._phrase or (self._how_loud(now), self._over_agent)
            self._phrase = None
            self._waiting.put_nowait((frame, loud, over_agent))
            if self._judging is None:
                self._judging = self.create_task(self._judge_all())
            return
        elif isinstance(frame, EndFrame | CancelFrame):
            await self._stop()
        await self.push_frame(frame, direction)

    async def cleanup(self) -> None:
        await self._stop()
        await super().cleanup()

    def _agent_can_be_heard(self, now: float) -> bool:
        return self._agent_is_speaking or now - self._agent_stopped < _ECHO_LASTS

    def _how_loud(self, now: float) -> float:
        start = self._phrase_began - _BEFORE_SPEECH
        sounds = [level for at, level in self._sound if start <= at <= now]
        # A short word is only a small part of the time around it.
        return float(np.percentile(sounds, 85)) if sounds else _SILENCE

    async def _judge_all(self) -> None:
        while True:
            frame, loud, over_agent = await self._waiting.get()
            measured = loud > _SILENCE
            below = self._voice.below(loud) if measured else 0.0
            try:
                frame.text = await self.judge(frame.text, below, over_agent)
            except Exception as error:  # Never stop listening because of this.
                logger.warning("Could not judge what was heard: %s", type(error).__name__)
            if frame.text.strip():
                if measured:
                    self._voice.learn(loud)
                await self.push_frame(frame)

    async def _stop(self) -> None:
        judging, self._judging = self._judging, None
        if judging:
            await self.cancel_task(judging)
