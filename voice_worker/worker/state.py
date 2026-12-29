"""What is known about one call while it is running."""

import asyncio
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime
from difflib import SequenceMatcher, get_close_matches
from typing import Any
from unicodedata import digit, name

from purti_shared.db import ResilientStore
from purti_shared.events import record_event
from purti_shared.models import CallEvent, EventType, Language, Speaker

from .form_filling import FormGuide
from .panel import Panels

# When both people are in one room, each phone picks up what Purti says on the other.
_ECHO_SECONDS = 15
_ECHO_WORDS = 4
_OWN_ECHO_WORDS, _LOUD_ECHO_WORDS = 3, 4
_SOUNDS_THE_SAME = 0.6
_MOST_OF_IT = 0.8
_NO_NAME = "[removed]"
_LONGEST_NAME = 5  # Words.
_LINES_TO_ANSWER_IN = 6
_LOOKS_LIKE = 0.5  # "Mandya" and "Maddur" do, "Mumbai" and "male" do not.
_NEARLY_THE_SAME = 0.8  # Such as "Delhi" and "Dehi".
_MOST = 0.6  # Of the words in a quotation, since the model may not copy it exactly.


_LINES_BACK = 6
_WORDS_TO_REPEAT = 5  # Shorter lines, such as "I am calling them now", may come again.
_NEARLY_THE_SAME_LINE = 0.8

_GIVES_A_NAME = re.compile(r"\bnames?\b|\bcalled\b|hesar|\bnaam\b|ಹೆಸರ|ನೇಮ್|नाम|नेम", re.I)


@dataclass
class Call:
    id: str
    session_id: str  # Whose live panel sees this call.
    language: Language  # What the other person is speaking now.
    store: ResilientStore
    elder_id: str | None = None
    panels: Panels | None = None  # Shows the visitor what happens on this call.
    # Deletes the recordings of their calls, if there can be any.
    delete_recordings: Callable[[], Awaitable[None]] | None = None
    name: str = ""  # What to call the elder, once it is known.
    name_in_doubt: str = ""  # Probably misheard, so they were asked to say it again.
    gave_no_name: bool = False  # What they last gave as their name is not one.
    names_refused: int = 0
    # The words around each refused name, and what is kept of them.
    _refused: list[tuple[re.Pattern, str]] = field(default_factory=list)
    opening: str = ""  # What they heard when the line opened, before the pipeline was ready.
    known: str = ""  # What Purti remembered about them when the call began.
    # All the words of the notices they shared, the latest first.
    papers: list[str] = field(default_factory=list)
    form: FormGuide | None = None  # The latest of them, if it is a form to fill in.
    papers_arriving: int = 0  # Shared on the page, and still being read.
    paper_news: str = ""  # About a notice that Purti has not told them about yet.
    paper_news_given: bool = False  # Whether the reply under way was asked to tell them.
    facts: list[str] = field(default_factory=list)  # What tools found out on this call.
    danger_flagged: bool = False
    unwell: bool = False  # They may need medical help.
    # The place to phone once the elder has answered, and how long the transcript was then.
    call_planned: tuple[str, int] | None = None
    # How often the agent was asked to look again at something, after which words of the elder.
    doubted: Counter[tuple[str, float]] = field(default_factory=Counter)
    # The last language other than English they spoke. Letters are often read out in English.
    indian_language: Language | None = None
    transcript: list[dict[str, str]] = field(default_factory=list)
    # What was said and what happened, in order, for the agent to look back on.
    journal: list[str] = field(default_factory=list)
    tasks: str = ""  # What the elder still wants done.
    tasks_seen: int = 0  # How much of the journal the task list covers.
    languages_used: list[str] = field(default_factory=list)
    forget: bool = False  # The elder asked Purti to forget, so save nothing from this call.
    # Gives the agent news that nobody on the call said, once there is a pause. By then it may be
    # out of date, so a check can be passed along. Set once the call is running.
    notify: Callable[..., Awaitable[None]] | None = None
    # Speaks a fixed sentence, given in every language. Set once the call is running.
    say: Callable[[dict[Language, str]], Awaitable[None]] | None = None
    # Waits until nobody is speaking. Set once the call is running.
    quiet: Callable[[], Awaitable[None]] | None = None
    # Ends this call once everything has been said. Set once the call is running.
    end: Callable[[], Awaitable[None]] | None = None
    last_heard: float = 0.0  # When the other person last spoke, on the monotonic clock.
    by_phone: bool = False
    over: bool = False  # Nobody is on the line any more, though something may still be saving.
    # Ends a browser call, because they are now talking to Purti somewhere else.
    move_away: Callable[[], Awaitable[None]] | None = None
    family_alerted: bool = False
    other_line: "Call | None" = None  # The call that runs alongside this one.
    # What they have just said, before it is certain that they have finished.
    hearing: str = ""
    news_came: bool = False  # Whether Purti is reacting to news, and not to the other person.
    ending: bool = False  # Time is nearly up, so nothing new should be started.
    follow: Callable[[Language], Awaitable[None]] | None = (
        None  # Switches the language being listened for.
    )
    # Words that were heard but not taken as the caller's, to notice when they are repeated.
    passed_over: list[str] = field(default_factory=list)
    _said: list[tuple[float, str]] = field(default_factory=list)
    _saves: set[asyncio.Task] = field(default_factory=set)

    def refuse_name(self, name: str, text: str = "") -> None:
        """Take what is not a name out of the conversation: out of `text`, or what was said so far.

        Only where it was given as a name, since "Test" is also a word in "blood test".
        """
        self.gave_no_name = True
        self.names_refused += 1
        said = [text] if text else [li["text"] for li in self.transcript if li["role"] != "agent"]
        for line in said:
            words = line.split()
            # Speech recognition may split a name, or join it, so compare whole stretches.
            spans = [
                (first, last)
                for first in range(len(words))
                for last in range(first + 1, min(len(words), first + _LONGEST_NAME) + 1)
            ]
            alike = {span: _alike(name, "".join(words[slice(*span)])) for span in spans}
            if not alike or max(alike.values()) < _SOUNDS_THE_SAME:
                continue
            first, last = max(alike, key=alike.get)
            before = words[max(0, first - 2) : first]
            # Alone, it only counts as the beginning of what was said.
            start = "" if before else r"(?:^|(?<=[\"\']))"
            around = r"\s+".join(re.escape(word) for word in words[max(0, first - 2) : last])
            self._refused.append((re.compile(start + around), " ".join([*before, _NO_NAME])))
        for entry in self.transcript:
            entry["text"] = self.without_refused(entry["text"])
        self.journal = [
            who + colon + self.without_refused(text)
            for who, colon, text in (line.partition(": ") for line in self.journal)
        ]

    def without_refused(self, text: str) -> str:
        for around, kept in self._refused:
            text = around.sub(lambda _, kept=kept: kept, text)
        return text

    def heard(self, language: Language) -> None:
        self.language = language
        if language != "en-IN":
            self.indian_language = language

    @property
    def changed_language(self) -> bool:
        """Whether another language than the present one was spoken on this call."""
        return any(used != self.language for used in self.languages_used)

    @property
    def reacting_to_news(self) -> bool:
        return self.news_came and not self.hearing

    @property
    def someone_spoke(self) -> bool:
        return any(line["role"] != "agent" for line in self.transcript)

    @property
    def is_planning_a_call(self) -> bool:
        """After some more lines, they are talking about something else."""
        planned = self.call_planned
        return planned is not None and len(self.transcript) - planned[1] <= _LINES_TO_ANSWER_IN

    def said_again(self) -> str:
        """What Purti has just said, if it had said nearly the same before. Otherwise empty."""
        said = [line["text"] for line in self.transcript if line["role"] == "agent"][-_LINES_BACK:]
        *before, last = [re.split(r"(?<=[.?!।])\s+", text) for text in said] or [[]]
        for sentence in last:
            if len(sentence.split()) < _WORDS_TO_REPEAT:
                continue
            for earlier in (one for line in before for one in line):
                if SequenceMatcher(None, earlier, sentence, False).ratio() >= _NEARLY_THE_SAME_LINE:
                    return sentence
        return ""

    def latest_words(self) -> str:
        """What the elder said since Purti last spoke to them, or just before that."""
        lines = [self.hearing] if self.hearing else []
        for line in reversed(self.transcript):
            if line["role"] != "agent":
                lines.insert(0, line["text"])
            elif lines:
                break
        return " ".join(lines)

    def said_before(self) -> str:
        """What Purti said last."""
        said = (line["text"] for line in reversed(self.transcript) if line["role"] == "agent")
        return next(said, "")

    def elder_said(self, quote: str, *, just_now: bool = False) -> bool:
        """Whether the elder really used these words. The spelling and script may differ."""
        said = (
            [self.latest_words()]
            if just_now
            else [
                self.hearing,
                *(line["text"] for line in self.transcript if line["role"] != "agent"),
            ]
        )
        return was_said(quote, said)

    def said_digits(self, number: str) -> bool:
        """Whether the elder read out this number, perhaps with pauses."""
        said = [line["text"] for line in self.transcript if line["role"] != "agent"]
        heard = "".join(
            str(digit(char)) for char in " ".join([*said, self.hearing]) if char.isdecimal()
        )
        # Numbers written out as words cannot be compared.
        return number in heard or len(heard) < len(number) / 2

    def has_come_up(self, name: str) -> bool:
        """Whether a name is in this conversation or in what Purti remembers, in any script."""
        # Kannada and Hindi add endings to a name, as in "Maddurinalli".
        spoken = (line["text"] for line in self.transcript)
        said = [self.known, *self.papers, self.hearing, *spoken]
        heard = [_loosely(word) for word in _words(" ".join(said))]
        parts = [_loosely(word) for word in re.findall(r"\w+", name)]
        return any(len(part) > 1 and any(w.startswith(part) for w in heard) for part in parts)

    def lines_with_a_name(self, place: str) -> list[str]:
        """Their words with this place in them, if they speak of a name each time.

        It can still be a place, as in "My name is Kamala, I live in Mysuru".
        """
        words = [_loosely(word) for word in re.findall(r"\w{3,}", place)][:1]
        if not words or not words[0]:
            return []
        spoken = [line["text"] for line in self.transcript if line["role"] != "agent"]
        lines = [
            text
            for text in [*spoken, self.hearing]
            if any(_loosely(word).startswith(words[0]) for word in _words(text))
        ]
        if lines:
            return lines if all(_GIVES_A_NAME.search(text) for text in lines) else []
        is_theirs = words[0] in [_loosely(word) for word in _words(self.name)]
        return [f"My name is {self.name}."] if is_theirs else []

    def heard_like(self, name: str) -> str:
        """The word of the elder that a name was probably misread from, if one looks like it."""
        name = name.lower()
        earlier = [line["text"] for line in self.transcript if line["role"] != "agent"]
        # What they have just said counts most. Purti's own words never do.
        for said in (self.latest_words(), " ".join(earlier)):
            best, word_for = _LOOKS_LIKE, ""
            for word in _words(said):
                spelt = in_english_letters(word).lower()[: len(name)]
                alike = SequenceMatcher(None, name, spelt, False).ratio()
                if len(spelt) > 3 and alike >= best:
                    best, word_for = alike, word
            if best >= _NEARLY_THE_SAME:
                return ""  # Speech recognition lost a sound, and the model put it right.
            if word_for:
                return word_for
        return ""

    def spoke(self, text: str) -> None:
        """Note what Purti said here, to recognise its echo on the other line."""
        self._said = [*self._said[-9:], (time.monotonic(), text)]

    def without_echo(self, text: str) -> str:
        """Leave out what the microphone picked up from Purti's voice on the other line."""
        if self.other_line is None:
            return text
        words = text.split()
        before = len(words)
        since = time.monotonic() - _ECHO_SECONDS
        for at, said in self.other_line._said:
            if at < since:
                continue
            # Short words made of vowels, such as "I", look different in each script.
            places = [place for place, word in enumerate(words) if _has_consonant(word)]
            heard = [_bare(words[place]) for place in places]
            spoken = [_bare(word) for word in said.split() if _has_consonant(word)]
            match = SequenceMatcher(None, heard, spoken, False).find_longest_match()
            if match.size >= _ECHO_WORDS:
                first, last = match.a, match.a + match.size - 1
                start = places[first - 1] + 1 if first else 0
                del words[start : places[last] + 1]
        if len(words) == before:
            return text
        return " ".join(words) if len(words) > 1 else ""

    def agreed_to_last_question(self) -> bool:
        """Whether the elder has spoken since Purti last asked them something.

        Purti still judges whether the answer was yes. This only guarantees that a question
        was asked, so an action needing consent can never be the first the elder hears of it.
        """
        elder_spoke = False
        for index, line in reversed(list(enumerate(self.transcript))):
            if line["role"] == "elder":
                elder_spoke = True
            elif elder_spoke:
                # The greeting is a question too, but not one about this action.
                return index > 0 and "?" in line["text"]
        return False

    def record(
        self,
        event_type: EventType,
        speaker: Speaker,
        text: str | None = None,
        language: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Send an event to the live panel without delaying the conversation."""
        event = CallEvent(
            session_id=self.session_id,
            call_id=self.id,
            event_type=event_type,
            speaker=speaker,
            text=text,
            language=language,
            payload=payload or {},
        )
        self._show(event.model_dump(mode="json"))
        self.save(record_event(self.store, event))

    def show(self, what: str, payload: dict[str, Any]) -> None:
        """Something that is only for the live panel, and is not kept."""
        self._show({"event_type": what, "session_id": self.session_id, "payload": payload})

    def _show(self, message: dict[str, Any]) -> None:
        if self.panels:
            at = datetime.now(UTC).isoformat(timespec="milliseconds")
            self.panels.show(self.session_id, message | {"at": at})

    def save(self, write: Coroutine[Any, Any, Any]) -> None:
        """Run a database write in the background. Writes keep their order."""
        task = asyncio.create_task(write)
        self._saves.add(task)
        task.add_done_callback(self._saves.discard)

    async def finish_saving(self) -> None:
        await asyncio.gather(*self._saves, return_exceptions=True)


def _alike(name: str, word: str) -> float:
    one, two = (re.sub(r"\W", "", in_english_letters(text).lower()) for text in (name, word))
    return SequenceMatcher(None, one, two, False).ratio()


def without_own_echo(text: str, said: str, *, faint: bool, at_start: bool = False) -> str:
    """Leave out Purti's own voice, which a loudspeaker sends back into the same microphone.

    People also repeat what they hear, but close to the microphone and seldom many words at once.
    `at_start` is for words that began just after Purti did: nobody can repeat it that quickly.
    """
    spoken = [in_english_letters(word).lower() for word in _words(said)]
    pieces = text.split()
    heard = [in_english_letters(word).lower().strip(".,?!।") for word in pieces]

    def same(word: str) -> str:
        close = get_close_matches(word, spoken, 1, _SOUNDS_THE_SAME)
        return close[0] if close else ""

    match = SequenceMatcher(None, [same(word) for word in heard], spoken, False)
    run = match.find_longest_match()
    if at_start and run.size == len(pieces):
        return ""
    if run.size < (_OWN_ECHO_WORDS if faint else _LOUD_ECHO_WORDS):
        return text
    if not faint and run.size < _MOST_OF_IT * len(pieces):
        return text
    return " ".join(pieces[: run.a] + pieces[run.a + run.size :])


# Speech recognition may write the same Kannada or Hindi words in Latin letters, so echoes are
# compared by their consonants. Both scripts list their letters in the same order in Unicode.
_CONSONANTS = dict(
    zip(
        range(0x15, 0x3A),
        "k k g g n c c j j n t t d d n t t d d n n p p b b m y r r l l l v s s s h".split(),
        strict=True,
    )
)


# "PIN code" and a six digit PIN are part of an address. Long numbers are on bills too, so they only
# count beside the word for a card.
_CODE_WORDS = r"\b(?:otp|cvv|cvc|password|passcode)\b|ಒಟಿಪಿ|ಓಟಿಪಿ|ಸಿವಿವಿ|ओटीपी|सीवीवी|पासवर्ड"
_PIN_WORDS = r"(?:\bpin\b|ಪಿನ್|पिन)(?!\s*-?\s*(?:code|ಕೋಡ್|कोड))"
_CARD_WORDS = r"\b(?:card|aadhaar|aadhar|adhar)\b|ಕಾರ್ಡ್|ಆಧಾರ್|कार्ड|आधार"


def _digits(least: int, most: int) -> str:
    return rf"\d(?:[ ,.-]*\d){{{least - 1},{most - 1}}}(?![ ,.-]*\d)"


_SECRETS = {
    "PIN, OTP or password": re.compile(
        rf"(?:{_CODE_WORDS})\D{{0,25}}{_digits(3, 8)}|{_PIN_WORDS}\D{{0,25}}{_digits(1, 5)}", re.I
    ),
    "card or Aadhaar number": re.compile(rf"(?:{_CARD_WORDS})\D{{0,30}}{_digits(11, 19)}", re.I),
}


# Sending money away, not the price of something they buy. Fraud always comes down to this.
_SENDS_MONEY = re.compile(
    r"\b(?:send|sent|transfer\w*|wire|deposit)\b.{0,40}(?:\bmoney\b|\brupees?\b|\bamount\b|₹|\brs\b|\d[\d,]{3,})"
    r"|(?:\bmoney\b|\brupees?\b|\bamount\b|₹).{0,40}\b(?:send|sent|transfer\w*|wire|deposit)\b"
    r"|\bgift cards?\b"
    r"|(?:ಹಣ|ದುಡ್ಡು|ರೂಪಾಯಿ|ಅಮೌಂಟ್).{0,40}(?:ಕಳಿಸ|ಕಳುಹಿಸ|ವರ್ಗಾ|ಟ್ರಾನ್ಸ್|ಜಮಾ)"
    r"|(?:पैसे|पैसा|रुपये|रुपए|रकम).{0,40}(?:भेज|ट्रांसफर|ट्रान्सफर|जमा)",
    re.I,
)


def sends_money(call: Call) -> str:
    """Whether the elder speaks of sending money: "now", "before" in the last sentences, or ""."""
    said = [line["text"] for line in call.transcript if line["role"] == "elder"][-_LINES_BACK:]
    found = [bool(_SENDS_MONEY.search(text)) for text in said]
    if not any(found):
        return ""
    return "now" if not any(found[:-1]) else "before"


def secret_in(text: str) -> str:
    """What kind of secret is written out in a text, if any. No place ever needs one."""
    return next((kind for kind, pattern in _SECRETS.items() if pattern.search(text)), "")


def without_secrets(text: str) -> str:
    """Elders read out PINs before anyone can stop them, so never keep the digits."""

    def hide(match: re.Match) -> str:
        return re.sub(r"\d", "•", match[0])

    for pattern in _SECRETS.values():
        text = pattern.sub(hide, text)
    return text


def was_said(quote: str, said: list[str]) -> bool:
    """Whether most of the words in a quotation were heard. The spelling and script may differ."""
    heard = {_bare(word) for text in said for word in text.split()}
    words = [_bare(word) for word in quote.replace(",", " ").split()]
    # Very short words, such as "I am", are in almost everything people say.
    words = [word for word in words if len(_sounds(word)) > 1] or words
    return bool(words) and sum(word in heard for word in words) >= _MOST * len(words)


def is_within(quote: str, text: str) -> bool:
    """Whether every quoted word is part of the text. Indian languages join words together."""
    joined = "".join(_sounds(word) for word in text.split())
    words = [_sounds(word) for word in quote.replace(",", " ").split()]
    return bool(words) and all(len(word) > 1 and word in joined for word in words)


def without_words(text: str, common: str) -> list[str]:
    """The words of a text that are not in a list, whatever script they are written in."""
    skip = {_bare(word) for word in common.split()}
    return [word for word in _words(text) if _bare(word) not in skip]


# English spellings, as Kannada and Hindi write the same sounds.
_SAME_SOUNDS = (
    (r"c(?!h)|q", "k"),
    ("x", "ks"),
    ("z", "j"),
    ("ph|f", "p"),
    ("wh|w", "v"),
)


# Letters whose Unicode names are not how people in India spell the sound.
_SPELT = {"CA": "CHA", "CHA": "CHHA", "NGA": "NA", "NYA": "NA", "SSA": "SHA", "VOCALIC R": "RU"}


# Hindi does not say the "a" at the end of a word, as in "Mysur", but Kannada does.
_SILENT_A = re.compile(r"(?<=[\u0900-\u097f])([\u0915-\u0939])(?![\w\u0900-\u097f])")


def in_english_letters(text: str) -> str:
    """Spell Kannada and Hindi words in English letters, which the model often gets wrong."""
    text = _SILENT_A.sub("\\1\u094d", text)
    letters: list[str] = []
    for char in text:
        found = re.fullmatch(
            # The "candra" vowels are for English words, such as the o in "doctor".
            r"(?:KANNADA|DEVANAGARI) (LETTER|VOWEL SIGN|SIGN) (?:CANDRA )?(.+)",
            name(char, ""),
        )
        if not found:
            letters.append(char)
            continue
        kind, sound = found.groups()
        sound = _SPELT.get(sound, sound).lower()
        if kind == "SIGN":  # Such as the one that takes the vowel away.
            if sound == "virama" and letters:
                letters[-1] = letters[-1].removesuffix("a")
            elif sound in ("anusvara", "candrabindu"):
                letters.append("n")
            continue
        if kind == "VOWEL SIGN" and letters:
            letters[-1] = letters[-1].removesuffix("a")
        sound = re.sub(r"^([tdnl])\1", r"\1", sound)  # TTA is a single letter.
        letters.append(re.sub(r"([aeiou])\1", r"\1", sound))
    return "".join(letters)


def _words(text: str) -> list[str]:
    return re.sub(r"[.,?!;:।]", " ", text).split()


def _loosely(word: str) -> str:
    """Also treats "Chicago" and "Shikago" as the same."""
    return re.sub("ch|sh|c", "s", _sounds(word))


def _has_consonant(word: str) -> bool:
    return bool(_sounds(word))


def _bare(word: str) -> str:
    return _sounds(word) or re.sub(r"[.,?!;:।]", "", word).lower()


def _sounds(word: str) -> str:
    word = re.sub(r"[.,?!;:।]", "", word).lower()
    for spelling, sound in _SAME_SOUNDS:
        word = re.sub(spelling, sound, word)
    letters = []
    for letter in word:
        code = ord(letter)
        for start in (0x0900, 0x0C80):  # Devanagari and Kannada
            if start <= code < start + 0x80:
                offset = code - start
                letter = "n" if offset == 0x02 else _CONSONANTS.get(offset, "")
        letters.append(letter)
    sounds = re.sub(r"[aeiou\W]|(?<=[bcdgjkpst])h|(?<=[b-df-hj-np-tv-xz])y", "", "".join(letters))
    return re.sub(r"(.)\1+", r"\1", sounds)
