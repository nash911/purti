"""Decides when the other person has finished speaking, and when Purti lets itself be stopped.

Waiting for a long silence after every sentence makes Purti slow, and a short one cuts elders off
when they pause to think. So a small local model listens to how each sentence ends. Purti waits
longer after one that sounds unfinished, and prepares its reply during the wait.
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable

from pipecat.audio.turn.base_turn_analyzer import BaseTurnAnalyzer, EndOfTurnState
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    InputAudioRawFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.turns.types import UserTurnSpeculation
from pipecat.turns.user_start import BaseUserTurnStartStrategy
from pipecat.turns.user_stop import BaseUserTurnStopStrategy

# How long to wait for the words of something that was heard but is not written down yet.
_WAIT_FOR_WORDS = 2.0
# A cough is shorter than this. Anything longer stops Purti before the words are known.
_LONG_SOUND = 0.6
# Purti pauses this long between sentences without having finished.
_BETWEEN_SENTENCES = 1.0
# Whoever speaks this soon after Purti starts was still in the middle of their own sentence.
_JUST_STARTED = 1.0
# Only sounds that never mean yes, because an answer must not be missed.
_HUM = re.compile(r"h+m+|m+|u+[hm]+|a+h+|o+h+|ಹ್?(ಮ್)+|ಉ?(ಮ್)+|ಆ+|ह्?(म्)+म?|उ?(म्)+म?|आ+|अ+", re.I)


def is_hum(text: str) -> bool:
    """Whether someone only made a sound that shows they are listening."""
    words = re.sub(r"[.,?!;:।…-]", " ", text).split()
    return bool(words) and all(_HUM.fullmatch(word) for word in words)


class TurnEnd(BaseUserTurnStopStrategy):
    """Ends a turn after a pause that depends on how the last sentence sounded.

    As soon as the words are known, the reply is prepared but held back. It is spoken if the pause
    lasts, and dropped if the person carries on.
    """

    def __init__(
        self,
        listener: BaseTurnAnalyzer,
        *,
        finished: float,
        unfinished: float,
        on_words: Callable[[str], None] = lambda text: None,
    ):
        """`on_words` is told what was said so far, just before a reply to it is prepared."""
        super().__init__()
        self._listener = listener
        self._pause = {True: finished, False: unfinished}
        self.on_words = on_words
        # Waits for anything that could still change the reply. Set by the call.
        self.settled: Callable[[], Awaitable[None]] | None = None
        self._open = False
        self._speaking = False
        self._words_missing = False
        self._sounded_finished = True
        self._stopped_at: float | None = None
        self._words: list[str] = []
        self._prepared: str | None = None
        self._timer: asyncio.Task | None = None

    @property
    def requires_vad(self) -> bool:
        return True

    @property
    def decision_scheduled(self) -> bool:
        return self._timer is not None

    async def setup(self, setup) -> None:
        await super().setup(setup)
        self._listener.set_sample_rate(setup.audio_in_sample_rate)

    async def cleanup(self) -> None:
        await self._stop_timer()
        await self._listener.cleanup()
        await super().cleanup()

    async def handle_user_turn_started(self) -> None:
        await self._stop_timer()
        self._open, self._words, self._prepared = True, [], None

    async def handle_user_turn_stopped(self) -> None:
        await self._stop_timer()
        self._open, self._words, self._stopped_at = False, [], None
        self._listener.clear()
        if self._prepared is not None:  # Something else ended the turn.
            self._prepared = None
            await self.cancel_user_turn_speculation()

    async def process_frame(self, frame: Frame) -> None:
        await super().process_frame(frame)
        if isinstance(frame, InputAudioRawFrame):
            self._listener.append_audio(frame.audio, self._speaking)
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            self._listener.update_vad_start_secs(frame.start_secs)
            self._speaking = self._words_missing = True
            self._prepared = None  # Pipecat drops the prepared reply itself.
            await self._stop_timer()
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self._speaking = False
            self._stopped_at = time.monotonic()
            state, _ = await self._listener.analyze_end_of_turn()
            self._sounded_finished = state == EndOfTurnState.COMPLETE
            await self._consider()
        elif isinstance(frame, TranscriptionFrame) and frame.text.strip():
            self._words.append(frame.text.strip())
            if not self._speaking:
                self._words_missing = False
            await self._consider()

    async def prepare_again(self) -> None:
        """Something the reply depends on has changed, such as the language."""
        if self._prepared is not None:
            await self.cancel_user_turn_speculation()
            await self.start_user_turn_speculation(UserTurnSpeculation(text=""))

    async def _consider(self) -> None:
        if not self._open or self._speaking:
            return
        text = " ".join(self._words)
        if text and not self._words_missing and text != self._prepared:
            if self._prepared is not None:
                await self.cancel_user_turn_speculation()
            self._prepared = text
            self.on_words(text)
            # Pipecat adds the words it has already received, which are all of them.
            await self.start_user_turn_speculation(UserTurnSpeculation(text=""))
        pause = self._pause[self._sounded_finished]
        if self._words_missing:
            pause = max(pause, _WAIT_FOR_WORDS)
        since = self._stopped_at or time.monotonic()
        await self._stop_timer()
        self._timer = self.task_manager.create_task(
            self._end_after(since + pause - time.monotonic()), f"{self}::pause"
        )

    async def _end_after(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))
        if self.settled:
            await self.settled()
        self._timer = None  # Ending the turn must not cancel this task.
        is_prepared, self._prepared = self._prepared is not None, None
        await self.report_user_turn_stopped(confirms_speculation=is_prepared)

    async def _stop_timer(self) -> None:
        timer, self._timer = self._timer, None
        if timer:
            await self.task_manager.cancel_task(timer)


class TurnStart(BaseUserTurnStartStrategy):
    """Lets people interrupt Purti with words, but not with a cough or a "hmm"."""

    def __init__(self) -> None:
        super().__init__()
        # On a call where Purti hears its own voice, sound alone must not stop it.
        self.needs_words = False
        self._agent_is_speaking = False
        self._agent_started = self._agent_stopped = float("-inf")
        self._open = False
        self._long_sound: asyncio.Task | None = None

    @property
    def requires_vad(self) -> bool:
        return True

    async def cleanup(self) -> None:
        await self._forget_sound()
        await super().cleanup()

    async def handle_user_turn_started(self) -> None:
        self._open = True
        await self._forget_sound()

    async def handle_user_turn_stopped(self) -> None:
        self._open = False

    async def process_frame(self, frame: Frame) -> None:
        now = time.monotonic()
        if isinstance(frame, BotStartedSpeakingFrame):
            if not self._agent_has_the_floor(now):
                self._agent_started = now
            self._agent_is_speaking = True
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._agent_is_speaking, self._agent_stopped = False, now
        elif self._open:
            return
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            if self.needs_words and self._agent_has_the_floor(now):
                return
            if not self._agent_has_the_floor(now) or now - self._agent_started < _JUST_STARTED:
                await self.report_user_turn_started()
            elif self._long_sound is None:
                self._long_sound = self.task_manager.create_task(
                    self._interrupt_if_long(), f"{self}::long_sound"
                )
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            await self._forget_sound()
        elif isinstance(frame, TranscriptionFrame) and frame.text.strip():
            if self._agent_has_the_floor(now) and is_hum(frame.text):
                await self.trigger_reset_aggregation()
            else:
                await self.report_user_turn_started()

    def _agent_has_the_floor(self, now: float) -> bool:
        return self._agent_is_speaking or now - self._agent_stopped < _BETWEEN_SENTENCES

    async def _interrupt_if_long(self) -> None:
        await asyncio.sleep(_LONG_SOUND)
        self._long_sound = None
        await self.report_user_turn_started()

    async def _forget_sound(self) -> None:
        sound, self._long_sound = self._long_sound, None
        if sound:
            await self.task_manager.cancel_task(sound)
