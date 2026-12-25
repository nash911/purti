"""The voice pipeline shared by every channel: transport -> STT -> LLM -> TTS -> transport."""

from dataclasses import dataclass

from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import BotStartedSpeakingFrame, BotStoppedSpeakingFrame, Frame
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
from pipecat.transports.base_transport import BaseTransport
from pipecat.turns.user_start import VADUserTurnStartStrategy
from pipecat.turns.user_turn_strategies import (
    MergeMode,
    UserTurnStrategies,
    UserTurnStrategiesParams,
)

from purti_shared.config import Settings
from purti_shared.models import Language
from purti_shared.sarvam_speech import speaker_for

from .language import LanguageFollower, VoiceFollower


@dataclass(frozen=True)
class AudioFormat:
    input_rate: int
    output_rate: int


BROWSER_AUDIO = AudioFormat(input_rate=16000, output_rate=24000)
# Twilio Media Streams are 8 kHz both ways.
PHONE_AUDIO = AudioFormat(input_rate=8000, output_rate=8000)


def build_stt(
    settings: Settings, audio: AudioFormat, silence_ms: int | None = None
) -> SarvamRealtimeSTTService:
    return SarvamRealtimeSTTService(
        api_key=_sarvam_key(settings),
        sample_rate=audio.input_rate,
        settings=SarvamRealtimeSTTService.Settings(
            model=settings.sarvam_stt_model,
            language=None,  # Detect it for each utterance, so elders can switch languages.
            silence_duration_ms=silence_ms or settings.end_of_turn_silence_ms,
        ),
    )


def build_tts(settings: Settings, audio: AudioFormat, language: Language) -> SarvamTTSService:
    # Without an explicit rate Bulbul speaks at 24 kHz, which phone calls would distort.
    return SarvamTTSService(
        api_key=_sarvam_key(settings),
        sample_rate=audio.output_rate,
        settings=SarvamTTSService.Settings(
            model=settings.sarvam_tts_model,
            language=language,
            voice=speaker_for(settings, language),
            pace=settings.tts_pace,
        ),
    )


class SpeakingMonitor(FrameProcessor):
    """Sits just before the output and knows whether Purti can be heard speaking."""

    def __init__(self) -> None:
        super().__init__()
        self.agent_is_speaking = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, BotStartedSpeakingFrame):
            self.agent_is_speaking = True
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self.agent_is_speaking = False
        await self.push_frame(frame, direction)


@dataclass(frozen=True)
class CallPipeline:
    worker: PipelineWorker
    aggregators: LLMContextAggregatorPair
    language: LanguageFollower
    voice: VoiceFollower
    speaking: SpeakingMonitor
    latency: UserBotLatencyObserver


def build_pipeline(
    settings: Settings,
    transport: BaseTransport,
    llm: FrameProcessor,
    *,
    audio: AudioFormat,
    language: Language,
    tools: ToolsSchema | None = None,
    silence_ms: int | None = None,
) -> CallPipeline:
    """Assemble one call's pipeline."""
    # Saaras decides when a turn ends. Local voice detection also starts turns, because it
    # notices an interruption sooner.
    aggregators = LLMContextAggregatorPair(
        LLMContext(tools=tools) if tools else LLMContext(),
        user_params=LLMUserAggregatorParams(
            # The default volume threshold is slow to notice quiet speakers.
            vad_analyzer=SileroVADAnalyzer(params=VADParams(min_volume=0.4)),
            user_turn_strategies=UserTurnStrategies(start=[VADUserTurnStartStrategy()]),
            user_turn_strategies_params=UserTurnStrategiesParams(
                start_merge_mode=MergeMode.EXTEND, stop_merge_mode=MergeMode.EXTEND
            ),
        ),
    )
    follower = LanguageFollower(language)
    voice = VoiceFollower(settings, language)
    speaking = SpeakingMonitor()
    latency = UserBotLatencyObserver()
    pipeline = Pipeline(
        [
            transport.input(),
            build_stt(settings, audio, silence_ms),
            follower,
            aggregators.user(),
            llm,
            voice,
            build_tts(settings, audio, language),
            speaking,
            transport.output(),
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
    return CallPipeline(worker, aggregators, follower, voice, speaking, latency)


def _sarvam_key(settings: Settings) -> str:
    if settings.sarvam_api_key is None:
        raise RuntimeError("SARVAM_API_KEY is not set")
    return settings.sarvam_api_key.get_secret_value()
