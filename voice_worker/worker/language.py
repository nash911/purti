"""Keeps Purti's voice in the language the elder is speaking."""

from typing import get_args

from pipecat.frames.frames import Frame, TranscriptionFrame, TTSUpdateSettingsFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.sarvam.tts import SarvamTTSService

from purti_shared.config import Settings
from purti_shared.models import Language
from purti_shared.sarvam_speech import speaker_for

SUPPORTED: tuple[Language, ...] = get_args(Language)

GREETINGS: dict[Language, str] = {
    "kn-IN": "ನಮಸ್ಕಾರ! ನಾನು ಪೂರ್ತಿ. ನಿಮಗೆ ಏನು ಸಹಾಯ ಬೇಕು?",
    "hi-IN": "नमस्ते! मैं पूर्ति हूँ। मैं आपकी क्या मदद कर सकती हूँ?",
    "en-IN": "Namaste! I am Purti. How can I help you today?",
}


class LanguageFollower(FrameProcessor):
    """Sits after speech recognition and switches the voice when the language changes."""

    def __init__(self, settings: Settings, language: Language):
        super().__init__()
        self._settings = settings
        self.language = language

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame) and self._should_switch(frame):
            self.language = str(frame.language)
            await self.push_frame(
                TTSUpdateSettingsFrame(
                    delta=SarvamTTSService.Settings(
                        language=self.language, voice=speaker_for(self._settings, self.language)
                    )
                )
            )
        await self.push_frame(frame, direction)

    def _should_switch(self, frame: TranscriptionFrame) -> bool:
        # One word such as "OK" or "hello" does not show which language someone is using.
        return (
            str(frame.language) in SUPPORTED
            and str(frame.language) != self.language
            and len(frame.text.split()) > 1
        )
