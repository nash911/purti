"""The voice pipeline shared by every channel: transport -> STT -> LLM -> TTS -> transport."""

from dataclasses import dataclass
from typing import Literal

from pipecat.audio.vad.silero import SileroVADAnalyzer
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

from purti_shared.config import Settings

Language = Literal["kn-IN", "hi-IN", "en-IN"]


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
    tts_settings = SarvamTTSService.Settings(
        model=settings.sarvam_tts_model, language=language, pace=settings.tts_pace
    )
    speaker = {
        "kn-IN": settings.sarvam_tts_speaker_kn,
        "hi-IN": settings.sarvam_tts_speaker_hi,
        "en-IN": settings.sarvam_tts_speaker_en_in,
    }[language]
    if speaker:
        tts_settings.voice = speaker
    # Without an explicit rate Bulbul speaks at 24 kHz, which phone calls would distort.
    return SarvamTTSService(
        api_key=_sarvam_key(settings), sample_rate=audio.output_rate, settings=tts_settings
    )


def build_worker(
    settings: Settings,
    transport: BaseTransport,
    llm: FrameProcessor,
    system_prompt: str,
    *,
    audio: AudioFormat,
    language: Language = "kn-IN",
) -> PipelineWorker:
    """Assemble one call's pipeline. Phase 2 supplies the transports and the LiteLLM agent."""
    context = LLMContext(messages=[{"role": "system", "content": system_prompt}])
    # Saaras decides when a turn ends. It still needs local voice detection to run.
    aggregators = LLMContextAggregatorPair(
        context, user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer())
    )
    pipeline = Pipeline(
        [
            transport.input(),
            build_stt(settings, audio),
            aggregators.user(),
            llm,
            build_tts(settings, audio, language),
            transport.output(),
            aggregators.assistant(),
        ]
    )
    return PipelineWorker(
        pipeline,
        params=PipelineParams(
            audio_in_sample_rate=audio.input_rate, audio_out_sample_rate=audio.output_rate
        ),
    )


def _sarvam_key(settings: Settings) -> str:
    if settings.sarvam_api_key is None:
        raise RuntimeError("SARVAM_API_KEY is not set")
    return settings.sarvam_api_key.get_secret_value()
