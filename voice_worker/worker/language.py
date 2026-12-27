"""Follows the language of the conversation, and matches Purti's voice to it."""

import re
from collections.abc import Callable
from typing import get_args

from pipecat.frames.frames import (
    Frame,
    InterruptionFrame,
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
ARE_YOU_THERE: dict[Language, str] = {
    "kn-IN": "ಹಲೋ, ನನ್ನ ಮಾತು ಕೇಳಿಸುತ್ತಿದೆಯಾ?",
    "hi-IN": "हैलो, क्या आपको मेरी आवाज़ आ रही है?",
    "en-IN": "Hello, can you hear me?",
}
TIME_IS_NEARLY_UP: dict[Language, str] = {
    "kn-IN": "ಈ ಕರೆ ಇನ್ನು ಸುಮಾರು ಒಂದು ನಿಮಿಷದಲ್ಲಿ ಮುಗಿಯುತ್ತದೆ. ಉಳಿದಿದ್ದನ್ನು ಮತ್ತೆ ಕರೆ ಮಾಡಿ ಕೇಳಬಹುದು.",
    "hi-IN": "यह कॉल अब लगभग एक मिनट में ख़त्म होगी। बाकी बातें आप फिर से कॉल करके पूछ सकते हैं।",
    "en-IN": "This call will end in about a minute. You can call me again for anything else.",
}
TIME_IS_UP: dict[Language, str] = {
    "kn-IN": "ಈ ಕರೆಯ ಸಮಯ ಮುಗಿಯಿತು. ದಯವಿಟ್ಟು ಮತ್ತೆ ಕರೆ ಮಾಡಿ. ನಮಸ್ಕಾರ.",
    "hi-IN": "इस कॉल का समय पूरा हो गया है। कृपया फिर से कॉल कीजिए। नमस्ते।",
    "en-IN": "Our time on this call is up. Please call me again. Goodbye.",
}

_KANNADA = re.compile(r"[\u0C80-\u0CFF]")
_DEVANAGARI = re.compile(r"[\u0900-\u0963\u0966-\u097F]")  # Without the shared danda marks.
_LATIN = re.compile(r"[A-Za-z]")
_LATIN_LETTERS_NEEDED = 12
_WORDS_TO_SWITCH = 6
_LANGUAGE_NAME = re.compile(
    r"english|hindi|kannada|ಇಂಗ್ಲಿಷ್|ಇಂಗ್ಲೀಷ್|ಹಿಂದಿ|ಕನ್ನಡ|अंग्रेज़ी|अंग्रेजी|इंग्लिश|हिंदी|हिन्दी|कन्नड़", re.I
)
# Replies in Kannada or Hindi can start with English words such as "Local Tours company".
_LABEL = re.compile(r"^\s*\[[^\]]*\]\s*")
_SENTENCE_END = re.compile(r"[.?!]\s*$")
_LATIN_LETTERS_WITHOUT_END = 80


def language_of(text: str, *, complete: bool = True) -> Language | None:
    """Tell the language from the script. None means it is not clear yet."""
    if _KANNADA.search(text):
        return "kn-IN"
    if _DEVANAGARI.search(text):
        return "hi-IN"
    letters = len(_LATIN.findall(text))
    return "en-IN" if letters >= (1 if complete else _LATIN_LETTERS_NEEDED) else None


class LanguageFollower(FrameProcessor):
    """Sits after speech recognition and notes which language the other person is speaking.

    One misheard phrase must not change the language of the whole conversation, so after the
    first words it takes a longer sentence, or two in a row, to switch.
    """

    def __init__(self, language: Language):
        super().__init__()
        self.language = language
        self._settled = False
        self._maybe: Language | None = None
        # Set by the call: whether to ignore other languages, and how to remove echoes.
        self.locked: Callable[[], bool] = lambda: False
        self.clean: Callable[[str], str] = lambda text: text

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame):
            frame.text = self.clean(frame.text)
            spoken = str(frame.language)
            if not frame.text:
                return
            if self.locked() and self._settled and spoken != self.language:
                return  # Someone else in the room, while this person is on hold.
            if spoken in SUPPORTED:
                self._hear(spoken, frame.text)
        await self.push_frame(frame, direction)

    def follow(self, language: Language) -> None:
        """The agent has understood which language they want, even if they said it in another."""
        self.language, self._settled, self._maybe = language, True, None

    def _hear(self, language: Language, text: str) -> None:
        words = len(text.split())
        # One word such as "OK" or "hello" does not show which language someone is using.
        if words < 2:
            return
        if language == self.language:
            self._maybe = None
        elif (
            not self._settled
            or words >= _WORDS_TO_SWITCH
            or language == self._maybe
            or _LANGUAGE_NAME.search(text)
        ):
            self.language, self._maybe = language, None
        else:
            self._maybe = language
        self._settled = True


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
        self._waiting: list[LLMTextFrame] = []  # Until the language of the reply is clear.
        self.language = language

    @property
    def words_in_reply(self) -> int:
        return len(self._reply.split())

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMFullResponseStartFrame):
            self._reply, self._decided, self._waiting = "", False, []
        elif isinstance(frame, LLMTextFrame) and not self._decided:
            self._reply += frame.text
            self._waiting.append(frame)
            if self._reply.lstrip().startswith("["):
                if "]" not in self._reply:
                    return
                # The model sometimes copies a label such as "[Update]", which is not speech.
                self._reply = _LABEL.sub("", self._reply)
                self._waiting = [LLMTextFrame(self._reply)] if self._reply else []
            await self._follow(self._language_so_far())
            if self._decided:
                await self._release(direction)
            return
        elif isinstance(frame, LLMFullResponseEndFrame) and not self._decided:
            await self._follow(language_of(self._reply))
            await self._release(direction)
        elif isinstance(frame, InterruptionFrame):
            self._waiting = []
        elif isinstance(frame, TTSSpeakFrame):
            await self._follow(language_of(frame.text))
        await self.push_frame(frame, direction)

    def _language_so_far(self) -> Language | None:
        language = language_of(self._reply, complete=False)
        if language != "en-IN" or self.language == "en-IN":
            return language
        whole = _SENTENCE_END.search(self._reply) or len(self._reply) > _LATIN_LETTERS_WITHOUT_END
        return language if whole else None

    async def _release(self, direction: FrameDirection) -> None:
        waiting, self._waiting = self._waiting, []
        for frame in waiting:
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
