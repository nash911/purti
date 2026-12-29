"""Rewrites the numbers that the voice reads wrongly."""

import re

from .form_filling import MONEY

# Bulbul v4 drops round tens after a hundred when it reads digits in Kannada: it says 650 as "six
# hundred", 1,150 as "eleven hundred". It reads the same number correctly when written in words.
_HUNDREDS = "ನೂರ ಇನ್ನೂರ ಮುನ್ನೂರ ನಾನೂರ ಐನೂರ ಆರುನೂರ ಏಳುನೂರ ಎಂಟುನೂರ ಒಂಬೈನೂರ".split()
_TENS = "ಹತ್ತು ಇಪ್ಪತ್ತು ಮೂವತ್ತು ನಲವತ್ತು ಐವತ್ತು ಅರವತ್ತು ಎಪ್ಪತ್ತು ಎಂಬತ್ತು ತೊಂಬತ್ತು".split()

# It also adds the word for hours to 7:00 itself, and then says it twice.
_FULL_HOUR = re.compile(
    r"(?<![\d:])(\d{1,2}):00(?!\d|\s*[AaPp]\.?[Mm])(?:\s*(ಗಂಟೆ|ಕ್ಕೆ|ಗೆ(?![\u0c80-\u0cff])))?"
)

# Many forms group digits with spaces, and the voice reads "25 000" as "twenty-five zero" in every
# language. PIN codes, phone and ticket numbers have spaces too, so without a currency only round
# thousands are amounts, and never three digits and three, like a PIN code.
_CURRENCY = "(?:" + "|".join(sorted(map(re.escape, MONEY))) + "|Rs\\.?)"
_SPACE = "[ \u00a0\u2009\u202f]"
_GROUPS = rf"[1-9]\d{{0,2}}(?:{_SPACE}\d{{3}})+"
_START, _END = rf"(?<![\w.:/,+-])(?<!\d{_SPACE})", rf"(?!{_SPACE}?\d|[.,:/]\d|\w)"
_RANGE = rf"{_GROUPS}(?:\s*[-–]\s*{_GROUPS})?"
_SPACED_AMOUNT = re.compile(
    rf"(?<!\w){_CURRENCY}\s?{_RANGE}{_END}"
    rf"|{_START}{_RANGE}\s?{_CURRENCY}(?!\w)"
    rf"|{_START}(?:[1-9]\d?|[1-9]\d{{0,2}}(?:{_SPACE}\d{{3}})+){_SPACE}000{_END}"
)
_BETWEEN_GROUPS = re.compile(rf"(?<=\d){_SPACE}(?=\d{{3}}(?!\d))")

_KANNADA = re.compile(r"[\u0c80-\u0cff]")
# Amounts, not parts of times, decimals, dates, codes or phone numbers.
_AMOUNT = re.compile(
    r"(?<![\w.:/,-])(\d{1,2}(?:,\d{2,3})*,\d{3}|\d{3}(?:,\d{3})+|\d{3,5})(?![\d:/-]|[.,]\d)"
)


async def speakable(text: str, _type: object = None) -> str:
    """A text transform for the voice only. Transcripts and the page keep the digits."""
    text = _SPACED_AMOUNT.sub(lambda amount: _BETWEEN_GROUPS.sub(",", amount[0]), text)
    if not _KANNADA.search(text):
        return text
    return _AMOUNT.sub(_in_words, _FULL_HOUR.sub(_full_hour, text))


def _full_hour(match: re.Match) -> str:
    ending = "ಗೆ" if match[2] in ("ಕ್ಕೆ", "ಗೆ") else ""
    return f"{match[1]} ಗಂಟೆ{ending}"


def _in_words(match: re.Match) -> str:
    number = int(match[0].replace(",", ""))
    above, rest = divmod(number, 1000)
    hundreds, tens = divmod(rest, 100)
    if not hundreds or not tens or tens % 10:
        return match[0]
    lakhs, thousands = divmod(above, 100)
    words = [f"{lakhs} ಲಕ್ಷದ"] if lakhs else []
    if thousands:
        words.append(f"{thousands} ಸಾವಿರದ")
    return " ".join([*words, _HUNDREDS[hundreds - 1], _TENS[tens // 10 - 1]])
