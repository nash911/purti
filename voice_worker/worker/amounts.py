"""What an amount that someone says is in the currency or unit of a box, and which range has it.

Left to itself, the model was wrong by a factor of ten, or chose the range by the bare number.
"""

import logging
import re
import time
from dataclasses import dataclass

import httpx

from purti_shared.config import Settings
from purti_shared.forms import Box
from purti_shared.llm import chat

logger = logging.getLogger(__name__)

# The daily rates of some 340 currencies, without a key: github.com/fawazahmed0/exchange-api
_RATES_URLS = (
    "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/usd.json",
    "https://latest.currency-api.pages.dev/v1/currencies/usd.json",
)
_RATES_LAST = 6 * 60 * 60
_SECONDS = 4
_UNITS = {  # In months, in metres and in square feet.
    "time": {"days": 12 / 365.25, "weeks": 84 / 365.25, "months": 1, "years": 12},
    "length": {"cm": 0.01, "metres": 1, "inches": 0.0254, "feet": 0.3048, "km": 1000},
    "area": {"square feet": 1, "square metres": 10.7639, "cents": 435.6, "acres": 43560},
}
_LESS = re.compile(r"\b(less|under|below|up to|maximum|max|not more|within)\b|[<≤]", re.I)
_MORE = re.compile(r"\b(more|over|above|exceed\w*|greater|minimum|min|from|at least)\b|[>≥+]", re.I)
_QUESTION = """An elderly person is filling in a form. They are at this box: {box}
Printed there: {printed}
Money on this form is in: {money}
They were asked: {said}
They answered: {words}

Which amount do they give for this box? Reply with one line of three parts, separated by |:
the amount in digits, such as 500000 for five lakh | the code of the unit that they said | the \
code of the unit in which the box counts.
A code is that of a currency, with three letters, or one of: {units}.
Never copy their word: रुपये, ರೂಪಾಯಿ and rupees are INR, साल and ವರ್ಷ are years.
Write - as the second part if they did not say the unit themselves, and as the third if it is not \
known. Write only - if they give no amount for this box.
Never convert the amount: "ten years" is 10 | years, even if the box counts in months. Only for \
two units at once, such as years and months, give the total in the smaller one."""


@dataclass
class Worth:
    """What Purti should know about the amount they gave."""

    text: str = ""
    is_other_unit: bool = False
    lacks_unit: bool = False  # Purti asks for it, and their answer completes the amount.


_rates: dict[str, float] = {}
_rates_from = float("-inf")


async def in_units_of_the_form(
    settings: Settings, box: Box, name: str, money: list[str], said: str, words: str
) -> Worth:
    settings = settings.model_copy(
        update={"litellm_model": settings.litellm_form_model, "litellm_reasoning_effort": None}
    )
    question = _QUESTION.format(
        box=name,
        printed="; ".join(box.parts + box.choices) or "nothing",
        money=", ".join(money) or "not known",
        units=", ".join(unit for units in _UNITS.values() for unit in units),
        said=said,
        words=words,
    )
    try:
        reply = await chat(
            settings, [{"role": "user", "content": question}], max_tokens=40, timeout=_SECONDS
        )
        amount, theirs, on_form = (part.strip() for part in reply.strip().split("|"))
        number = float(amount.replace(",", ""))
    except ValueError:
        return Worth()  # They gave no amount.
    except Exception as error:
        logger.warning("Could not read an amount: %s", type(error).__name__)
        return Worth()
    if theirs == "-" and on_form in money and on_form != "INR":
        return Worth(
            f"They gave the amount {_shown(number)} without its currency, and the form counts in "
            f"{on_form}. Ask only whether they mean that or rupees. ",
            lacks_unit=True,
        )
    if on_form == "-" and len(theirs) == 3 and theirs.isupper():
        return Worth(
            f"They gave {_shown(number)} {theirs}, but the form does not say in which currency it "
            "counts. Tell them to write the currency beside the number. "
        )
    if "-" in (theirs, on_form) or theirs.lower() == on_form.lower():
        return Worth(_to_write(box, number, on_form))
    result = await convert(number, theirs, on_form)
    if result is None:
        return Worth(
            f"They gave the amount in {theirs}, but the form counts in {on_form}, and you cannot "
            "work it out now. Say so, and that they can leave this box for later. ",
            is_other_unit=True,
        )
    return Worth(
        f"The form counts in {on_form}, so the number they gave must not be written. "
        f"{_shown(number)} {theirs} is about {_shown(result)} {on_form}. Say both. "
        f"{_to_write(box, result, on_form)}",
        is_other_unit=True,
    )


async def convert(number: float, theirs: str, on_form: str) -> float | None:
    for units in _UNITS.values():
        if theirs.lower() in units and on_form.lower() in units:
            return number * units[theirs.lower()] / units[on_form.lower()]
    rates = await rates_of_today()
    if not {theirs.lower(), on_form.lower()} <= rates.keys():
        return None
    return number / rates[theirs.lower()] * rates[on_form.lower()]


async def rates_of_today() -> dict[str, float]:
    """Also asked for as soon as a form arrives, so that no reply has to wait for it."""
    global _rates, _rates_from
    if time.monotonic() - _rates_from < _RATES_LAST:
        return _rates
    async with httpx.AsyncClient(timeout=_SECONDS / 2) as client:
        for url in _RATES_URLS:
            try:
                found = (await client.get(url)).raise_for_status().json()["usd"]
                _rates, _rates_from = found, time.monotonic()
                break
            except Exception as error:
                logger.warning("No exchange rates: %s", type(error).__name__)
    return _rates  # Older ones are still about right.


def range_of(choices: list[str], number: float) -> str:
    """The one printed range that has this number in it."""
    number = round(number)
    fitting = []
    for choice in choices:
        # Thousands can be apart: "SEK 15 001 - 40 000", "15,001 to 40,000".
        found = re.findall(r"\d+(?:[ \u00a0,.’']\d{2,3})*(?!\d)", choice)
        ends = [int(re.sub(r"\D", "", one)) for one in found]
        if len(ends) == 2 and ends[0] <= number <= ends[1]:
            fitting.append(choice)
        elif len(ends) == 1 and _LESS.search(choice) and number <= ends[0]:
            fitting.append(choice)
        elif len(ends) == 1 and not _LESS.search(choice) and _MORE.search(choice):
            if number >= ends[0]:
                fitting.append(choice)
    return fitting[0] if len(fitting) == 1 else ""


def _to_write(box: Box, number: float, unit: str) -> str:
    if chosen := range_of(box.choices, number):
        return f'It falls into "{chosen}", so that is the one to tick, and no other. '
    if any(re.search(r"\d", choice) for choice in box.choices):
        return ""
    return f"So {_shown(number)}{f' {unit}' if unit != '-' else ''} is what goes in this box. "


def _shown(number: float) -> str:
    """Rounded to what someone would say, but exact where it came out even."""
    if number >= 1000 and number != round(number):
        digits = len(str(int(number)))
        number = round(number, 2 - digits)
    return f"{round(number, 1):,.10g}"
