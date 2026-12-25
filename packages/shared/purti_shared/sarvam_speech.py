"""One-off speech recognition and synthesis. Live calls stream through Pipecat instead."""

import base64

from sarvamai import AsyncSarvamAI

from .config import Settings
from .models import Language


def sarvam_client(settings: Settings) -> AsyncSarvamAI:
    if settings.sarvam_api_key is None:
        raise RuntimeError("SARVAM_API_KEY is not set")
    return AsyncSarvamAI(api_subscription_key=settings.sarvam_api_key.get_secret_value())


def speaker_for(settings: Settings, language: Language) -> str:
    return {
        "kn-IN": settings.sarvam_tts_speaker_kn,
        "hi-IN": settings.sarvam_tts_speaker_hi,
        "en-IN": settings.sarvam_tts_speaker_en_in,
    }[language]


async def transcribe_clip(settings: Settings, wav: bytes) -> tuple[str, str | None]:
    """Transcribe up to 30 seconds of audio. Returns the text and detected language code."""
    result = await sarvam_client(settings).speech_to_text.transcribe(
        file=("clip.wav", wav, "audio/wav"),
        model=settings.sarvam_stt_model,
        mode="transcribe",
        language_code="unknown",
    )
    return result.transcript, result.language_code


async def synthesize(settings: Settings, text: str, language: Language) -> bytes:
    """Return the text spoken aloud, as a WAV file."""
    result = await sarvam_client(settings).text_to_speech.convert(
        text=text,
        model=settings.sarvam_tts_model,
        speaker=speaker_for(settings, language),
        target_language_code=language,
        pace=settings.tts_pace,
    )
    return base64.b64decode("".join(result.audios))
