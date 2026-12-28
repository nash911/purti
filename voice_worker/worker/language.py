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
    STTUpdateSettingsFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    TTSUpdateSettingsFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.sarvam.stt import SarvamRealtimeSTTService
from pipecat.services.sarvam.tts import SarvamTTSService
from pipecat.transcriptions.language import Language as SpeechLanguage

from purti_shared.config import Settings
from purti_shared.models import Language
from purti_shared.sarvam_speech import speaker_for

SUPPORTED: tuple[Language, ...] = get_args(Language)

# Purti's first words, played the moment a line opens. What follows depends on who is calling.
OPENING: dict[Language, str] = {
    "kn-IN": "ನಮಸ್ಕಾರ! ನಾನು ಪೂರ್ತಿ.",
    "hi-IN": "नमस्ते! मैं पूर्ति हूँ।",
    "en-IN": "Namaste! I am Purti.",
}
OPENING_TO_PLACES: dict[Language, str] = {
    "kn-IN": "ನಮಸ್ಕಾರ! ನಾನು ಪೂರ್ತಿ, ಒಬ್ಬ ಹಿರಿಯರ ಪರವಾಗಿ ಕರೆ ಮಾಡುತ್ತಿರುವ AI ಸಹಾಯಕಿ.",
    "hi-IN": "नमस्ते! मैं पूर्ति हूँ, एक बुज़ुर्ग की ओर से फ़ोन कर रही AI सहायक।",
    "en-IN": "Hello! I am Purti, an AI assistant calling for an elderly person.",
}
HOW_CAN_I_HELP: dict[Language, str] = {
    "kn-IN": "ನಿಮಗೆ ಏನು ಸಹಾಯ ಬೇಕು?",
    "hi-IN": "मैं आपकी क्या मदद कर सकती हूँ?",
    "en-IN": "How can I help you today?",
}
HOW_CAN_I_HELP_BY_NAME: dict[Language, str] = {
    "kn-IN": "{name} ಅವರೇ, ನಿಮಗೆ ಏನು ಸಹಾಯ ಬೇಕು?",
    "hi-IN": "{name} जी, मैं आपकी क्या मदद कर सकती हूँ?",
    "en-IN": "{name}, how can I help you today?",
}
ASK_THEIR_NAME: dict[Language, str] = {
    "kn-IN": "ನಿಮ್ಮ ಹೆಸರು ಏನು?",
    "hi-IN": "आपका नाम क्या है?",
    "en-IN": "May I know your name?",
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
GOODBYE: dict[Language, str] = {
    "kn-IN": "ಸರಿ, ಮತ್ತೆ ಮಾತಾಡೋಣ. ನಮಸ್ಕಾರ!",
    "hi-IN": "ठीक है, फिर बात करेंगे। नमस्ते!",
    "en-IN": "Alright, we will talk again. Goodbye!",
}
PHONE_IS_LINKED: dict[Language, str] = {
    "kn-IN": "ಸರಿ, ಈ ಕರೆ ಈಗ ವೆಬ್ ಪುಟದಲ್ಲಿ ಕಾಣಿಸುತ್ತದೆ.",
    "hi-IN": "ठीक है, अब यह कॉल वेब पेज पर दिखेगी।",
    "en-IN": "Done, this call now shows on the web page.",
}
CODE_IS_WRONG: dict[Language, str] = {
    "kn-IN": "ಆ ಕೋಡ್ ಸರಿಯಾಗಿಲ್ಲ. ದಯವಿಟ್ಟು ಮತ್ತೆ ಒತ್ತಿ.",
    "hi-IN": "वह कोड सही नहीं है। कृपया फिर से दबाइए।",
    "en-IN": "That code is not right. Please key it in again.",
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
_LANGUAGE_NAME = re.compile(
    r"english|hindi|kannada|ಇಂಗ್ಲಿಷ್|ಇಂಗ್ಲೀಷ್|ಹಿಂದಿ|ಕನ್ನಡ|अंग्रेज़ी|अंग्रेजी|इंग्लिश|हिंदी|हिन्दी|कन्नड़", re.I
)
_SPEAKING = re.compile(
    r"speak|talk|tell|say|reply|answer|maat|hel|baat|bol|bata"
    r"|ಮಾತ|ಹೇಳ|ಸ್ಪೀಕ್|ಟಾಕ್|ಟೆಲ್|बात|बोल|बता|स्पीक|टॉक|टेल|मात"
    # Not knowing a language is a wish for another one.
    r"|know|understand|gott|barat|bart|baral|samajh|aata|aati|nahi"
    r"|ಗೊತ್ತ|ಬರತ್ತ|ಬರುತ್ತ|ಬರಲ್ಲ|ಬರೋ|ಅರ್ಥ|ಸಮಜ್|ಆತಾ|ಆತೀ|ನಹೀ|समझ|आता|आती|नहीं|गोत्त|बर",
    re.I,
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
    """Sits after speech recognition and tells it which language to listen for.

    Saaras can detect the language itself, but it takes short Kannada and Hindi sentences for
    English. So it is told the language, and `spoken_language` notices when that changes.
    """

    def __init__(self, language: Language):
        super().__init__()
        self.language = language
        # Set by the call: whether to stay with this language, and how to remove echoes.
        self.locked: Callable[[], bool] = lambda: False
        self.clean: Callable[[str], str] = lambda text: text

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame):
            frame.text = self.clean(frame.text)
            if not frame.text:
                return
        await self.push_frame(frame, direction)

    async def follow(self, language: Language) -> None:
        if language == self.language:
            return
        self.language = language
        change = SarvamRealtimeSTTService.Settings(language=SpeechLanguage(language))
        await self.push_frame(STTUpdateSettingsFrame(delta=change), FrameDirection.UPSTREAM)


def may_ask_for_a_language(text: str) -> bool:
    """Whether someone names a language and speaking or knowing it: "talk to me in Hindi"."""
    return bool(_LANGUAGE_NAME.search(text) and _SPEAKING.search(text))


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
