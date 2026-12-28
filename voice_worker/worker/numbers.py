"""Writes out the Kannada numbers that the voice reads wrongly."""

import re

# Bulbul v4 drops round tens after a hundred when it reads digits in Kannada: it says 650 as "six
# hundred", 1,150 as "eleven hundred". It reads the same number correctly when written in words.
_HUNDREDS = "ನೂರ ಇನ್ನೂರ ಮುನ್ನೂರ ನಾನೂರ ಐನೂರ ಆರುನೂರ ಏಳುನೂರ ಎಂಟುನೂರ ಒಂಬೈನೂರ".split()
_TENS = "ಹತ್ತು ಇಪ್ಪತ್ತು ಮೂವತ್ತು ನಲವತ್ತು ಐವತ್ತು ಅರವತ್ತು ಎಪ್ಪತ್ತು ಎಂಬತ್ತು ತೊಂಬತ್ತು".split()

_KANNADA = re.compile(r"[\u0c80-\u0cff]")
# Amounts, not parts of times, decimals, dates, codes or phone numbers.
_AMOUNT = re.compile(
    r"(?<![\w.:/,-])(\d{1,2}(?:,\d{2,3})*,\d{3}|\d{3}(?:,\d{3})+|\d{3,5})(?![\d:/-]|[.,]\d)"
)


async def speakable(text: str, _type: object = None) -> str:
    """A text transform for the voice only. Transcripts and the page keep the digits."""
    return _AMOUNT.sub(_in_words, text) if _KANNADA.search(text) else text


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
