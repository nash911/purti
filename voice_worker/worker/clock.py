"""Clock times as people say them, so that the model never has to work them out.

Given 16:45, it told an elder that their train leaves at 5:45.
"""

import re
from datetime import datetime, time

_TIME = re.compile(r"(?<![\d:])(\d{1,2}):([0-5]\d)(?!\d)")
# Such as 6 o'clock. The Kannada word for hours has another ending when it is a time.
_FULL_HOUR = re.compile(r"(?<![\d:.,])(\d{1,2})\s*(?:o.?clock|[ap]\.?m\b|ಗಂಟೆಗೆ|बजे)", re.I)
_WRITTEN_WITH_A_DOT = re.compile(r"(?<![\d:.])(\d{1,2})\.([0-5]\d)(?!\d)")
_NUMBER_ALONE = re.compile(r"(?<![\d:.,/-])\d{1,2}(?![\d:/-]|[.,]\d)")


def clock_time(moment: datetime | time | str) -> str:
    """Such as 4:45 PM, also from "16:45". Anything that is not a time stays as it is."""
    if isinstance(moment, str):
        found = _TIME.fullmatch(moment.strip())
        if not found or int(found[1]) > 24:
            return moment
        moment = time(int(found[1]) % 24, int(found[2]))
    return f"{moment.hour % 12 or 12}:{moment:%M} {'PM' if moment.hour >= 12 else 'AM'}"


def without_times(text: str) -> str:
    return _FULL_HOUR.sub(" ", _TIME.sub(" ", text))


def times_without_source(said: str, source: str) -> list[str]:
    """Times that the source does not have, whether it counts to 12 or to 24."""
    written = _TIME.findall(source) + _WRITTEN_WITH_A_DOT.findall(source)
    known = {(int(hour) % 12, int(minute)) for hour, minute in written}
    # "Open from 10 to 7".
    known |= {(int(number) % 12, 0) for number in _NUMBER_ALONE.findall(source) if int(number) < 13}
    told = _TIME.findall(said) + [(hour, "00") for hour in _FULL_HOUR.findall(said)]
    return [
        f"{int(hour)}:{minute}"
        for hour, minute in told
        if (int(hour) % 12, int(minute)) not in known
    ]
