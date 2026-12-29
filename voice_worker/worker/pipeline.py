"""The voice pipeline shared by every channel: transport -> STT -> LLM -> TTS -> transport."""

import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    TTSAudioRawFrame,
    TTSTextFrame,
)
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.sarvam.stt import SarvamRealtimeSTTService
from pipecat.services.sarvam.tts import SarvamTTSService
from pipecat.transcriptions.language import Language as SpeechLanguage
from pipecat.transports.base_transport import BaseTransport
from pipecat.turns.empty_user_turn import EmptyUserTurnConfig
from pipecat.turns.user_turn_strategies import UserTurnStrategies

from purti_shared.config import Settings
from purti_shared.models import Language
from purti_shared.sarvam_speech import speaker_for

from .attention import Attention, CallerVAD, CallerVoice
from .language import LanguageFollower, VoiceFollower
from .numbers import speakable
from .turns import TurnEnd, TurnStart

# Saaras writes down each phrase after this much silence. `TurnEnd` decides when it is their turn
# to be answered, so this only affects how soon the words are known.
_PHRASE_SILENCE_MS = 300
_LONGEST_SILENCE = 0.6
_ECHO_SECONDS = 20  # A whole reply, since its text can come before its sound.
_WORDS_KEPT = 200
_GO_ON = (
    "A sound cut you off, with no words for you in it, such as a noise or other people talking. In "
    "one short sentence, finish what they have not heard yet. Do not greet, apologise, mention the "
    "sound, or ask them to repeat anything."
)


@dataclass(frozen=True)
class AudioFormat:
    input_rate: int
    output_rate: int


BROWSER_AUDIO = AudioFormat(input_rate=16000, output_rate=24000)
# Phone lines carry 8 kHz both ways. Purti's voice is only reduced to that on its way to Twilio, so
# that recordings and the page keep it clear.
PHONE_AUDIO = AudioFormat(input_rate=8000, output_rate=24000)


@dataclass(frozen=True)
class Pauses:
    """Seconds of silence before a reply, by how the last sentence sounded."""

    finished: float
    unfinished: float


def build_stt(
    settings: Settings, audio: AudioFormat, language: Language
) -> SarvamRealtimeSTTService:
    return SarvamRealtimeSTTService(
        api_key=_sarvam_key(settings),
        sample_rate=audio.input_rate,
        settings=SarvamRealtimeSTTService.Settings(
            model=settings.sarvam_stt_model,
            language=SpeechLanguage(language),
            silence_duration_ms=_PHRASE_SILENCE_MS,
        ),
    )


def build_tts(settings: Settings, audio: AudioFormat, language: Language) -> SarvamTTSService:
    return SarvamTTSService(
        api_key=_sarvam_key(settings),
        sample_rate=audio.output_rate,
        settings=SarvamTTSService.Settings(
            model=settings.sarvam_tts_model,
            language=language,
            voice=speaker_for(settings, language),
            pace=settings.tts_pace,
        ),
        text_transforms=[("*", speakable)],
    )


class SilenceTrimmer(FrameProcessor):
    """Shortens long silences in Purti's speech.

    Bulbul sometimes ends a reply with many seconds of silence. Purti would seem to be speaking
    all that time, and the next reply would have to wait.
    """

    def __init__(self) -> None:
        super().__init__()
        self._silent = 0  # Samples of silence at the end of the audio so far.

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TTSAudioRawFrame):
            samples = np.frombuffer(frame.audio, dtype=np.int16)
            if samples.size:
                places = np.arange(samples.size)
                last_sound = np.maximum.accumulate(np.where(samples, places, -1 - self._silent))
                silence = places - last_sound
                self._silent = int(silence[-1])
                kept = samples[silence <= _LONGEST_SILENCE * frame.sample_rate]
                if not kept.size:
                    return
                if kept.size < samples.size:
                    frame.audio = kept.tobytes()
                    frame.num_frames = kept.size
        await self.push_frame(frame, direction)


class SpeakingMonitor(FrameProcessor):
    """Sits just before the output and knows whether Purti can be heard speaking."""

    def __init__(self) -> None:
        super().__init__()
        self.agent_is_speaking = False
        self._words: deque[tuple[float, str]] = deque(maxlen=_WORDS_KEPT)

    def said_lately(self) -> str:
        """What Purti has just said here, or is saying now. Its transcript comes too late."""
        since = time.monotonic() - _ECHO_SECONDS
        return " ".join(text for at, text in self._words if at >= since)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, BotStartedSpeakingFrame):
            self.agent_is_speaking = True
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self.agent_is_speaking = False
        elif isinstance(frame, TTSTextFrame):
            self._words.append((time.monotonic(), frame.text))
        await self.push_frame(frame, direction)


@dataclass(frozen=True)
class CallPipeline:
    worker: PipelineWorker
    aggregators: LLMContextAggregatorPair
    language: LanguageFollower
    attention: Attention
    voice: VoiceFollower
    speaking: SpeakingMonitor
    latency: UserBotLatencyObserver
    turn_end: TurnEnd
    turn_start: TurnStart


def build_pipeline(
    settings: Settings,
    transport: BaseTransport,
    llm: FrameProcessor,
    *,
    audio: AudioFormat,
    language: Language,
    tools: ToolsSchema | None = None,
    pauses: Pauses | None = None,
    listeners: Sequence[FrameProcessor] = (),
    in_a_home: bool = False,
) -> CallPipeline:
    """Assemble one call's pipeline.

    `in_a_home` there is more noise, so Purti goes on after one instead of asking what was said.
    """
    after_noise = (
        EmptyUserTurnConfig(interrupted_prompt=_GO_ON) if in_a_home else EmptyUserTurnConfig()
    )
    pauses = pauses or Pauses(
        settings.finished_pause_ms / 1000, settings.unfinished_pause_ms / 1000
    )
    turn_end = TurnEnd(
        LocalSmartTurnAnalyzerV3(), finished=pauses.finished, unfinished=pauses.unfinished
    )
    turn_start = TurnStart()
    caller = CallerVoice()
    aggregators = LLMContextAggregatorPair(
        LLMContext(tools=tools) if tools else LLMContext(),
        user_params=LLMUserAggregatorParams(
            # The default volume threshold is slow to notice quiet speakers.
            vad_analyzer=CallerVAD(caller, VADParams(min_volume=0.4)),
            user_turn_strategies=UserTurnStrategies(start=[turn_start], stop=[turn_end]),
            empty_user_turn=after_noise,
        ),
    )
    follower = LanguageFollower(language)
    attention = Attention(caller)
    voice = VoiceFollower(settings, language)
    speaking = SpeakingMonitor()
    latency = UserBotLatencyObserver()
    pipeline = Pipeline(
        [
            transport.input(),
            build_stt(settings, audio, language),
            follower,
            attention,
            aggregators.user(),
            llm,
            voice,
            build_tts(settings, audio, language),
            SilenceTrimmer(),
            speaking,
            transport.output(),
            *listeners,
            aggregators.assistant(),
        ]
    )
    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(
            audio_in_sample_rate=audio.input_rate, audio_out_sample_rate=audio.output_rate
        ),
        observers=[latency],
        enable_rtvi=False,
    )
    return CallPipeline(
        worker, aggregators, follower, attention, voice, speaking, latency, turn_end, turn_start
    )


def _sarvam_key(settings: Settings) -> str:
    if settings.sarvam_api_key is None:
        raise RuntimeError("SARVAM_API_KEY is not set")
    return settings.sarvam_api_key.get_secret_value()
