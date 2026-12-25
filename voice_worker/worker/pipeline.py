"""The voice pipeline shared by every channel: transport -> STT -> LLM -> TTS -> transport."""

from dataclasses import dataclass

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameProcessor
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

from .language import LanguageFollower


@dataclass(frozen=True)
class AudioFormat:
    input_rate: int
    output_rate: int


BROWSER_AUDIO = AudioFormat(input_rate=16000, output_rate=24000)
# Twilio Media Streams are 8 kHz both ways.
PHONE_AUDIO = AudioFormat(input_rate=8000, output_rate=8000)


def build_stt(settings: Settings, audio: AudioFormat) -> SarvamRealtimeSTTService:
    return SarvamRealtimeSTTService(
        api_key=_sarvam_key(settings),
        sample_rate=audio.input_rate,
        settings=SarvamRealtimeSTTService.Settings(
            model=settings.sarvam_stt_model,
            language=None,  # Detect it for each utterance, so elders can switch languages.
            silence_duration_ms=settings.end_of_turn_silence_ms,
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


@dataclass(frozen=True)
class CallPipeline:
    worker: PipelineWorker
    aggregators: LLMContextAggregatorPair
    language: LanguageFollower
    latency: UserBotLatencyObserver


def build_pipeline(
    settings: Settings,
    transport: BaseTransport,
    llm: FrameProcessor,
    *,
    audio: AudioFormat,
    language: Language,
) -> CallPipeline:
    """Assemble one call's pipeline."""
    # Saaras decides when a turn ends. Local voice detection also starts turns, because it
    # notices an interruption sooner.
    aggregators = LLMContextAggregatorPair(
        LLMContext(),
        user_params=LLMUserAggregatorParams(
            # The default volume threshold is slow to notice quiet speakers.
            vad_analyzer=SileroVADAnalyzer(params=VADParams(min_volume=0.4)),
            user_turn_strategies=UserTurnStrategies(start=[VADUserTurnStartStrategy()]),
            user_turn_strategies_params=UserTurnStrategiesParams(
                start_merge_mode=MergeMode.EXTEND, stop_merge_mode=MergeMode.EXTEND
            ),
        ),
    )
    follower = LanguageFollower(settings, language)
    latency = UserBotLatencyObserver()
    pipeline = Pipeline(
        [
            transport.input(),
            build_stt(settings, audio),
            follower,
            aggregators.user(),
            llm,
            build_tts(settings, audio, language),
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
    return CallPipeline(worker, aggregators, follower, latency)


def _sarvam_key(settings: Settings) -> str:
    if settings.sarvam_api_key is None:
        raise RuntimeError("SARVAM_API_KEY is not set")
    return settings.sarvam_api_key.get_secret_value()
