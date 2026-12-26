"""Follows the language of the conversation, and matches Purti's voice to it."""

import re
from typing import get_args

from pipecat.frames.frames import (
    Frame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    TTSUpdateSettingsFrame,
)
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
ONE_MOMENT: dict[Language, str] = {
    "kn-IN": "ಒಂದು ನಿಮಿಷ, ನಾನು ನೋಡುತ್ತೇನೆ.",
    "hi-IN": "एक मिनट, मैं देखती हूँ।",
    "en-IN": "One moment, let me check.",
}
THANK_YOU_GOODBYE: dict[Language, str] = {
    "kn-IN": "ತುಂಬಾ ಧನ್ಯವಾದಗಳು. ನಮಸ್ಕಾರ.",
    "hi-IN": "बहुत धन्यवाद। नमस्ते।",
    "en-IN": "Thank you very much. Goodbye.",
}

PLEASE_HOLD: dict[Language, str] = {
    "kn-IN": "ಒಂದು ನಿಮಿಷ ಲೈನ್‌ನಲ್ಲಿ ಇರಿ, ಅವರನ್ನು ಕೇಳಿ ಹೇಳುತ್ತೇನೆ.",
    "hi-IN": "एक मिनट लाइन पर रहिए, मैं उनसे पूछकर बताती हूँ।",
    "en-IN": "Please hold for a moment, I will just check with them.",
}
STILL_CHECKING: dict[Language, str] = {
    "kn-IN": "ದಯವಿಟ್ಟು ಇನ್ನೊಂದು ಕ್ಷಣ ಇರಿ, ಕೇಳುತ್ತಿದ್ದೇನೆ.",
    "hi-IN": "बस एक पल और रुकिए, मैं पूछ रही हूँ।",
    "en-IN": "Just a moment more please, I am still checking.",
}
TIME_IS_UP: dict[Language, str] = {
    "kn-IN": "ಈ ಕರೆಯ ಸಮಯ ಮುಗಿಯಿತು. ದಯವಿಟ್ಟು ಮತ್ತೆ ಕರೆ ಮಾಡಿ. ನಮಸ್ಕಾರ.",
    "hi-IN": "इस कॉल का समय पूरा हो गया है। कृपया फिर से कॉल कीजिए। नमस्ते।",
    "en-IN": "Our time on this call is up. Please call me again. Goodbye.",
}

_KANNADA = re.compile(r"[\u0C80-\u0CFF]")
_DEVANAGARI = re.compile(r"[\u0900-\u0963\u0966-\u097F]")  # Without the shared danda marks.
_LATIN = re.compile(r"[A-Za-z]")
# Replies in Kannada or Hindi can start with an English word such as "OPD".
_LATIN_LETTERS_NEEDED = 12


def language_of(text: str, *, complete: bool = True) -> Language | None:
    """Tell the language from the script. None means it is not clear yet."""
    if _KANNADA.search(text):
        return "kn-IN"
    if _DEVANAGARI.search(text):
        return "hi-IN"
    letters = len(_LATIN.findall(text))
    return "en-IN" if letters >= (1 if complete else _LATIN_LETTERS_NEEDED) else None


class LanguageFollower(FrameProcessor):
    """Sits after speech recognition and notes which language the other person is speaking."""

    def __init__(self, language: Language):
        super().__init__()
        self.language = language

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        # One word such as "OK" or "hello" does not show which language someone is using.
        if (
            isinstance(frame, TranscriptionFrame)
            and str(frame.language) in SUPPORTED
            and len(frame.text.split()) > 1
        ):
            self.language = str(frame.language)
        await self.push_frame(frame, direction)


class VoiceFollower(FrameProcessor):
    """Sits before speech synthesis and picks the voice for the language of each reply.

    The reply decides, not the elder: someone reading an English letter aloud still gets their
    answer in Kannada.
    """

    def __init__(self, settings: Settings, language: Language):
        super().__init__()
        self._settings = settings
        self._reply = ""
        self._decided = False
        self.language = language

    @property
    def reply_has_words(self) -> bool:
        return bool(self._reply.strip())

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMFullResponseStartFrame):
            self._reply, self._decided = "", False
        elif isinstance(frame, LLMTextFrame) and not self._decided:
            self._reply += frame.text
            await self._follow(language_of(self._reply, complete=False))
        elif isinstance(frame, LLMFullResponseEndFrame) and not self._decided:
            await self._follow(language_of(self._reply))
        elif isinstance(frame, TTSSpeakFrame):
            await self._follow(language_of(frame.text))
        await self.push_frame(frame, direction)

    async def _follow(self, language: Language | None) -> None:
        if language is None:
            return
        self._decided = True
        if language == self.language:
            return
        self.language = language
        voice = SarvamTTSService.Settings(
            language=language, voice=speaker_for(self._settings, language)
        )
        await self.push_frame(TTSUpdateSettingsFrame(delta=voice))
