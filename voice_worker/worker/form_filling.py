"""Keeps the place while Purti guides someone through a form, one box at a time."""

import asyncio
import logging
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any

from purti_shared.config import Settings
from purti_shared.forms import Box
from purti_shared.llm import chat, decide_all

from .amounts import Worth, in_units_of_the_form

logger = logging.getLogger(__name__)

_LONGEST_LABEL = 110
_LIKELY = 0.5
# Boxes are about similar things, so without a number, be sure. Even more so with one of the
# same name, such as the surname of someone else.
_SURELY_ANOTHER, _SURELY_ONE_ALIKE = 0.5, 0.7
# Moving on too early leaves a box empty, so be sure that they are done with it.
_GOES_ON, _SURELY_NEXT, _SURELY = 0.6, 0.85, 0.75
_NEXT, _HERE = "next", "here"
_BOXES_AHEAD = 40
# Those of ISO 4217 that are likely on a form, without the ones that are also English words.
MONEY = set(
    "AED AUD BDT BHD BND BRL BTN CAD CHF CNY CZK DKK EGP ETB EUR FJD GBP GHS HKD HUF IDR ILS INR "
    "ISK JOD JPY KES KRW KWD LKR MAD MMK MUR MVR MXN MYR MZN NAD NGN NOK NPR NZD OMR PHP PKR PLN "
    "QAR RON RSD RUB RWF SAR SCR SEK SGD THB TTD TWD TZS UAH UGX USD UZS VND XAF XOF ZAR ZMW "
    "$ € £ ₹".split()
)
_MOST_NAMED = 3
_MOST_ALIKE = 6  # Boxes to choose from in a second look.
# Without this, Purti counted for itself, and they looked for a number that is not there.
_NO_NUMBER = ", which has no number, so never say one for it"
_NONE_LEFT = (
    "They want to go back to a box that they left for later, but you know of none. Say only that, "
    "and ask what that box was about. The form is not done yet. "
)
_MIXED_UNITS = (
    "On this form they have given an amount in another currency or unit than the form has, so "
    "never take a bare number of theirs for one in that of the form: ask which one they mean. "
)
_SECONDS, _SECONDS_LONGER = 6, 0.6  # What comes later still helps with their next words.
_WAITS = (0, 1.5)  # Before each try, since the usual reason is too many requests at once.
_ALSO_EMPTY = """An elderly person is filling in a paper form with an assistant.
They are at the box: {box}{only_for}
The assistant said: {said}
They answered: {words}

These boxes come next:
{listed}

First line of your reply: the thing or person that they have just said they do not have, what \
they said never happened, or what is not so for them, in a few words. If they left the box empty \
for a reason that the assistant gave, it is that. If they only say that a box is ticked, done or \
not for them, or that they do not know or find something, it is what the box asks about, or - if \
unclear.
Second line: the numbers before the boxes that ask for details of that very thing, person or \
event, so that nothing can be written there, separated by commas, or - if there are none. A box \
about something else stays open, even if it is similar: without a job now, they can still have had \
one before, without a home phone, they can still have a mobile phone, and without this \
citizenship, they have another. If they are \
not among those whom this box is only for, the boxes that are only for the same people belong to \
the list too. Boxes that depend on another question stay open. When unsure, a box stays open."""


_RETURNS = {
    "type": "choice",
    "instructions": "They had put the form away to do something else. What are their latest words "
    "about?",
    "criteria": {
        "elsewhere": "Something else than the form: they answer what the assistant has asked them "
        "about another matter, such as their address or phone number for a call, ask for something "
        "else, only say okay, yes or thanks, or say again that they do not want the form now",
        "goes_on": "They ask to go on with the form, or where they were in it",
        "a_box": "They ask about a box of the form, or say that one is filled in",
    },
}


@dataclass
class FormGuide:
    boxes: list[Box]
    helping: bool = False  # Whether they have asked to be guided through it.
    at: int = 0
    done: set[int] = field(default_factory=set)  # Written, or left empty on purpose.
    talking_of_it: bool = False  # Whether their latest words are about the form.
    moved: bool = False  # Whether their latest words brought them to another box.
    later: set[int] = field(default_factory=set)  # They want to come back to these.
    emptied: list[int] = field(default_factory=list)  # Settled by their latest words.
    before: int | None = None  # The box they went on from with their latest words.
    mixes_units: bool = False  # Whether they gave an amount in, say, another currency.
    worth: str = ""  # The amount that they gave for this box, in the unit of the form.
    amount_without_unit: str = ""  # Their words, when Purti must ask which currency it was.
    fits_better: bool = False  # Whether what they said brought them here from another box.
    none_left: bool = False  # Whether they want to go back to a box, but left none for later.
    # Which boxes stay empty, if that was not known in time for the reply.
    pending: asyncio.Task[list[int]] | None = field(default=None, compare=False)

    @property
    def finished(self) -> bool:
        return len(self.done) == len(self.boxes)

    def known_late(self) -> set[int]:
        if self.pending and self.pending.done() and not self.pending.cancelled():
            return set(self.pending.result()) - {self.at}
        return set()

    def blanks_of(self, index: int) -> set[int]:
        """A numbered box can have more blanks, which follow it without a number of their own."""
        end = index + 1
        while end < len(self.boxes) and not self.boxes[end].number and self.boxes[index].number:
            if self.boxes[end].section != self.boxes[index].section:
                break
            end += 1
        return set(range(index, end))

    def number_of(self, index: int) -> str:
        """Its own number, or that of the box in which it is one of several blanks."""
        numbered = (at for at in range(index, -1, -1) if self.boxes[at].number)
        owner = next(numbered, None)
        inside = owner is not None and index in self.blanks_of(owner)
        return self.boxes[owner].number if inside else ""

    def following(self) -> int | None:
        """The next box that is not done. Those that were skipped or left for later come last."""
        order = [*range(self.at + 1, len(self.boxes)), *range(self.at + 1)]
        return next((index for index in order if index not in self.done), None)


async def follow(settings: Settings, guide: FormGuide, said: str, words: str) -> FormGuide:
    """Where they are after their latest words. `said` is what Purti told them just before."""
    if not guide.helping:
        about = {
            "wants": {
                "type": "choice",
                "instructions": "An elderly person has shared an empty form with a voice "
                "assistant. Going by their latest words, do they want help with filling it in?",
                "criteria": {
                    "yes": "They ask what to write, how to fill it in, or to be told box by box, "
                    "or they say yes to an offer to fill it in together.",
                    "no": "They only ask what the paper is, by when or whether it arrived, or talk "
                    "about something else.",
                },
            }
        }
        state = {"assistant_said": said, "latest_words": words}
        chances = (await decide_all(settings, state, about))["wants"]
        helping = chances["yes"] >= _LIKELY
        return replace(guide, helping=helping, talking_of_it=helping, moved=helping)
    box = guide.boxes[guide.at]
    names = {f"box_{index}": _name(one) for index, one in enumerate(guide.boxes)}
    questions = {
        "about": {
            "type": "choice",
            "instructions": "What do their latest words do?",
            "criteria": {
                "finished": "They say that the box is filled in, ticked or left empty, that they "
                "have done it, that it is not for them, agree to go on, or ask what comes after "
                "it.",
                "later": "They want to leave just this box for now and come back to it, or go on "
                "without it because they do not know the answer now or must look for it.",
                "not_finished": "They ask what to write or tick here, ask or say something about a "
                "box, only answer a question "
                "about themselves or their family, such as with a bare yes or no, did not "
                "understand, object, ask to hear it again, cannot find the box, are still "
                "writing, or say that it is not done yet.",
                "something_else": "They want a short break, are back from one and ask where you "
                "both were, only ask how many boxes are left, are tired, want to stop or do the "
                "rest another day, say goodbye, or bring up something that has nothing to do "
                "with the form, such as their health, the weather or the time.",
            },
        },
        "wanted": {
            "type": "choice",
            "instructions": "Which box do they want to hear about now? Choose a particular box "
            "only if their latest words ask about it by its number, its name or what it is "
            "for. A box that they only say is finished is not one they ask about, nor one "
            "that they only give an answer for, nor a word of the box they are at.",
            "criteria": {
                _HERE: "the box they are at, or none in particular",
                _NEXT: "whatever comes next, as they are done with this one",
            }
            | {
                f"box_{index}": "They left this one for later. " * (index in guide.later)
                + names[f"box_{index}"]
                for index in range(len(guide.boxes))
                if index != guide.at
            },
        },
    }
    # A number is easy to hear, so ask about just that box.
    spoken = {int(number) for number in re.findall(r"(?<![\d.,])\d+(?![.,]?\d)", words)}
    for index, one in enumerate(guide.boxes):
        if one.number.isdecimal() and int(one.number) in spoken:
            questions[f"box_{index}"] = {
                "type": "choice",
                "instructions": f"They say the number {one.number}. What do they mean by it?",
                "criteria": {
                    "asks": f"They want to hear about box {one.number}, {one.label}, ask if they "
                    "should fill it in, or say that it was skipped or left out.",
                    "finished": f"They only say that box {one.number} is filled in.",
                    "other": "The number is not a box, but a part of a date, an address, an "
                    "amount or something else.",
                },
            }
    questions["lacks"] = {
        "type": "choice",
        "instructions": "Do they say in their latest words that they themselves do not have some "
        "thing or person, that something never happened to them, that they are not among those "
        "whom the box is for, or that they left it empty for such a reason?",
        "criteria": {
            "yes": "yes, such as no job, no phone, no husband any more, never, nobody with them, "
            "or just no to a question whether they have it or whether it is so for them",
            "no": "no, or they only do not know, find, see or remember something, do not have it "
            "with them now, or say that a box is not for them without a reason",
        },
    }
    questions["another"] = {
        "type": "choice",
        "instructions": "Are their latest words about another box than the one they are at?",
        "criteria": {
            "yes": "yes, they ask about it, want to go to it, or want to change what is in it",
            "no": "no, or they only ask what comes next, ask to hear something again, ask how the "
            "assistant knows something, or tell something about themselves",
        },
    }
    questions["back"] = {
        "type": "choice",
        "instructions": "Do they ask to return now to a box that they left for later before?",
        "criteria": {
            "yes": "yes, to the one that they left, skipped or wanted to do later, without saying "
            "what else it is about",
            "named": "they want to go back to one that they describe by what is in it, or to the "
            "one just before this",
            "no": "no, they only say that this box is done, ask what is next, want to leave this "
            "box for later too, or made a mistake in a box that they have already filled in",
        },
    }
    questions["matter"] = {
        "type": "choice",
        "instructions": "What are their latest words about?",
        "criteria": {
            "form": "The form: what to write, a word on it, whether a box is done, empty or for "
            "later, or an answer about themselves for it, such as that they have none of what the "
            "box is about",
            "stop": "Closing or stopping the whole form, now or for good, or doing the rest "
            "another time",
            "other": "A different matter that they want help with or talk about, such as something "
            "broken at home, a phone call, a trip, the news, food or their health",
        },
    }
    if not guide.talking_of_it:
        questions["returns"] = _RETURNS
    questions["amount"] = {
        "type": "choice",
        "instructions": "Do they name an amount or a number of something in their latest words?",
        "criteria": {
            "yes": "yes, such as of money, months, people or square feet, in digits or words",
            "no": "no, or only the number of a box, a date, an address, a phone or other number",
        },
    }
    state = {
        "situation": "A voice assistant guides an elderly person through a form, box by box.",
        "box_they_are_at": _name(box),
        "its_lines": box.parts + box.choices,
        "it_is_only_for": box.only_if or "everyone",
        "assistant_said": said,
        "latest_words": words,
    }
    answers = await decide_all(settings, state, questions)
    if not guide.talking_of_it:
        # They put it away. An answer to another question of Purti is not about the form.
        now = max(answers["returns"], key=answers["returns"].get)
        if now == "elsewhere":
            return replace(
                guide, moved=False, emptied=[], before=None, none_left=False, fits_better=False
            )
        if now == "goes_on":
            return replace(
                guide, talking_of_it=True, moved=True, emptied=[], before=None, fits_better=False
            )
    emptied, pending = guide.known_late(), guide.pending
    if pending and pending.done():
        pending = None
    if answers["lacks"]["yes"] >= _LIKELY:
        empty = asyncio.create_task(_also_empty(settings, guide, said, words))
        await asyncio.wait({empty}, timeout=_SECONDS_LONGER)
        if empty.done():
            emptied |= set(empty.result())
        else:
            pending = empty
    about, where = answers["about"], answers["wanted"]
    goes_on = about["finished"] + about["later"] >= _GOES_ON or (
        where[_NEXT] >= _SURELY_NEXT and about["not_finished"] + about["something_else"] < _SURELY
    )
    left = guide.later - {guide.at}
    wants_back = answers["back"]["yes"] >= _LIKELY
    goes_back = bool(left) and wants_back
    target = await _another_box(settings, guide, state, answers, names, goes_back)
    worth, amount = guide.worth, Worth()
    if answers["amount"]["yes"] >= _LIKELY or guide.amount_without_unit:
        amount = await in_units_of_the_form(
            settings,
            box if target is None else guide.boxes[target],
            _name(box if target is None else guide.boxes[target]),
            _money_of(guide.boxes),
            said,
            f"{guide.amount_without_unit} {words}".strip(),
        )
        worth = amount.text or worth
    is_settled = about["later"] >= _LIKELY or about["finished"] >= (
        _SURELY if amount.text else _LIKELY
    )
    if worth and (amount.is_other_unit or amount.lacks_unit or not is_settled):
        goes_on = False  # They need to hear first what to write or tick.
    if wants_back and not left:
        goes_on = about["finished"] >= _LIKELY
    later = goes_on and about["later"] > about["finished"] and not goes_back
    finished = about["finished"] >= _LIKELY if goes_back else goes_on and not later
    # "Let us leave this one for later" can sound like stopping, but only about this box.
    settles_a_box = about["finished"] + about["later"] >= _GOES_ON
    is_away = about["something_else"] >= _LIKELY or (
        answers["matter"]["form"] < _LIKELY and not settles_a_box
    )
    moved = replace(
        guide,
        done=set(guide.done),
        later=set(guide.later),
        talking_of_it=not is_away,
        emptied=sorted(emptied - guide.done),
        pending=pending,
        worth=worth,
        amount_without_unit=words if amount.lacks_unit and not guide.amount_without_unit else "",
        mixes_units=guide.mixes_units or amount.is_other_unit,
        none_left=wants_back and not left,
        before=guide.at if goes_on else None,
    )
    moved.done |= set(moved.emptied)
    for key in answers.keys() & names.keys():
        if answers[key]["finished"] >= _LIKELY:
            moved.done |= guide.blanks_of(int(key.removeprefix("box_")))
    if finished or guide.at in moved.done:
        finished = True
        moved.done.add(guide.at)
        moved.later.discard(guide.at)
    elif later:
        moved.later.add(guide.at)
    if target is not None:
        moved.at = target
        moved.talking_of_it = True
        moved.done.discard(moved.at)
    elif goes_back:
        moved.at = min(left)
    elif finished or later:
        following = moved.following()
        moved.at = guide.at if following is None else following
    moved.moved = moved.at != guide.at
    moved.fits_better = moved.moved and target is not None
    if moved.moved and target is None:
        moved.worth = moved.amount_without_unit = ""
    return moved


async def _another_box(
    settings: Settings,
    guide: FormGuide,
    state: dict,
    answers: dict[str, dict[str, float]],
    names: dict[str, str],
    goes_back: bool,
) -> int | None:
    """The box that they ask about or give something for, if it is not the one they are at."""
    here = f"box_{guide.at}"
    asked = [
        key
        for key in answers.keys() & names.keys()
        if key != here and answers[key]["asks"] >= _LIKELY
    ]
    if asked:
        return int(asked[0].removeprefix("box_"))
    if goes_back or answers["another"]["yes"] < _LIKELY:
        return None
    where = answers["wanted"]
    likely = sorted(where.keys() & names.keys() - {here}, key=where.get, reverse=True)
    if not likely:
        return None
    alike = _first_word(names[likely[0]]) == _first_word(names[here])
    if where[likely[0]] >= (_SURELY_ONE_ALIKE if alike else _SURELY_ANOTHER):
        return int(likely[0].removeprefix("box_"))
    # A long form has several boxes that nearly fit, and then none of them stands out. So look
    # again at just those.
    second = {
        "type": "choice",
        "instructions": "They are at one box of a form, but speak about something that belongs in "
        "another. Which box is it for? Go by what they have or want to write.",
        "criteria": {
            key: f"{names[key]}. {guide.boxes[int(key.removeprefix('box_'))].meaning}"
            for key in likely[:_MOST_ALIKE]
        }
        | {
            _HERE: f"{names[here]}. That is the box they are at. Also if they only ask what a word "
            "in it means, or to hear it again",
            "none": "none of these",
        },
    }
    fits = (await decide_all(settings, state, {"which": second}))["which"]
    best = max(fits, key=fits.get)
    return None if best in (_HERE, "none") else int(best.removeprefix("box_"))


async def _also_empty(settings: Settings, guide: FormGuide, said: str, words: str) -> list[int]:
    """ "I have no job" also settles the employer's phone number and address."""
    ahead = [at for at in range(guide.at + 1, len(guide.boxes)) if at not in guide.done]
    ahead, box = ahead[:_BOXES_AHEAD], guide.boxes[guide.at]
    listed = "\n".join(
        f"{at}: {_name(one)}. {one.meaning}{f' Only for: {one.only_if}' if one.only_if else ''}"
        for at, one in ((at, guide.boxes[at]) for at in ahead)
    )
    settings = settings.model_copy(
        update={
            "litellm_model": settings.litellm_form_model,
            "litellm_fallback_model": None,
            "litellm_reasoning_effort": None,
        }
    )
    question = _ALSO_EMPTY.format(
        box=_name(box),
        only_for=f" Only for: {box.only_if}" if box.only_if else "",
        said=said,
        words=words,
        listed=listed,
    )
    messages = [{"role": "user", "content": question}]
    for wait in _WAITS:
        await asyncio.sleep(wait)
        try:
            reply = await chat(settings, messages, max_tokens=150, timeout=_SECONDS)
            break
        except Exception as error:
            logger.warning("Could not tell which boxes stay empty: %s", type(error).__name__)
    else:
        return []
    named = {int(number) for number in re.findall(r"\d+", reply.strip().partition("\n")[2])}
    return [at for at in ahead if at in named]


def _money_of(boxes: list[Box]) -> list[str]:
    """The currencies printed on the form, most often first. Few boxes name their own."""
    printed = " ".join(
        " ".join([one.label, one.which, one.section, *one.parts, *one.choices]) for one in boxes
    )
    codes = [code for code in re.findall(r"\b[A-Z]{3}\b|[$€£₹]", printed) if code in MONEY]
    return [code for code, _ in Counter(codes).most_common(_MOST_NAMED)]


def _first_word(name: str) -> str:
    return re.sub(r"^[\d.]+[a-h]?\.? ", "", name).split()[0].lower()


def _name(box: Box) -> str:
    name = f"{box.number}. {box.label}" if box.number else box.label
    details = ", ".join(
        detail for detail in (box.which, box.section[: _LONGEST_LABEL // 2]) if detail
    )
    return f"{name[:_LONGEST_LABEL]} ({details})" if details else name[:_LONGEST_LABEL]


def about_the_form(guide: FormGuide) -> str:
    """What Purti needs for its next reply. With the whole form to look at, it lost its place."""
    if not guide.helping:
        return (
            f"The document they shared is an empty form with {len(guide.boxes)} boxes. If they "
            "want help with it, go through it with them one box at a time, starting with "
            f"{_printed(guide, 0)}. Never read out a list of boxes or box numbers. "
        )
    if not guide.talking_of_it:
        left = len(guide.boxes) - len(guide.done)
        return (
            "They have put the form that they shared away for now, and are busy with something "
            "else. Say nothing about it or its boxes, and do not ask about it, until they do. "
            f"Only if they ask: they were at {_printed(guide, guide.at)}, and {left} are left. "
        )
    if guide.finished:
        return (
            "They have now been through every box of the form they shared. Say so warmly, and that "
            "they should read it through once and sign it if it asks for that. If they ask about "
            "a box, help them with it. "
        )
    box = guide.boxes[guide.at]
    numbered = bool(guide.number_of(guide.at))
    details = [
        f"What it means: {box.meaning}" if box.meaning else "",
        f"It is a table, with a row for each one they have. A row has: {'; '.join(box.parts)}. Go "
        "through it with them one thing at a time."
        if box.is_table and box.parts
        else f"It has these lines to write on: {'; '.join(box.parts)}."
        if box.parts
        else "",
        f"It has these tick boxes: {'; '.join(box.choices)}. Only they know which one is right, so "
        "ask, unless they have already told you."
        if box.choices and not guide.worth
        else "",
        f'It is not for everyone: it says "{box.only_if}". Unless they have told you enough to be '
        "sure, first ask only whether that is so for them, in simple words. If not, they leave "
        "all of it empty."
        if box.only_if and not box.note
        else "",
        f'Right beside it is printed: "{box.note}". That decides who fills it in and how, so go by '
        "all of it, and tell them what matters of it for them. They are a person, so an "
        "individual is what they are, and what is only for companies stays empty."
        if box.note
        else "",
        f'The top of the form says about it: "{box.rule}" That goes only for the people it names. '
        "Everyone else fills in this box as usual."
        if box.rule
        else "",
        guide.worth,
    ]
    left = len(guide.boxes) - len(guide.done | {guide.at})
    part = f', in the part "{box.section}" of the form' if box.section else ""
    after = (
        "This is the last box. "
        if not left
        else f"If they ask how many are left: {left} after this one. You get the next one once "
        "they say that this one is done, so never name or start another box, nor ask whether to go "
        "on. "
    )
    begins_a_part = (
        box.section and guide.at > 0 and guide.boxes[guide.at - 1].section != box.section
    )
    start = (
        f"What they have just asked or said belongs in this box{part}, and not in the one before. "
        "Tell them that with its printed name, and then what to write there, going by what they "
        "have just told you. "
        if guide.fits_better
        else "They have come to this box just now, so say which box it is, by its "
        + ("number and its printed name" if numbered else "printed name")
        + ", and what it means in simple words. Of a long name, say only the first words. "
        + (
            f'Say also that the part "{box.section}" of the form begins here. '
            "If that part is about another person or thing that they may not have, and they have "
            "not said so, ask first whether they do. " * bool(begins_a_part)
        )
        + ("They had left it for later, so remind them of that. " * (guide.at in guide.later))
        + _about_the_box_before(guide)
        if guide.moved
        else "They are still at this box, so do not introduce it again. Answer just what they "
        "asked or said about it, in new words. "
    )
    return (
        "You are helping them fill in the form that they shared. They write on the paper "
        "themselves and tell you when a box is done. You cannot see the paper, so you never write "
        "or tick anything, nor offer to or say that you did. You keep the place, and it is never "
        "your turn to skip one. "
        f"The box now is {_printed(guide, guide.at)}{_NO_NUMBER * (not numbered)}. "
        f"{' '.join(line for line in details if line)} {after}{start}{_about_the_empty_ones(guide)}"
        "You know nothing about them that is not in their own words or your notes: not whether "
        "they are a man or a woman, married, working or travelling for pleasure, nor their "
        "nationality, where they live, who invites them or who pays. Do not guess it from how they "
        "speak, and never say that they told you something that is not in this conversation. If "
        "they ask how you know, say so honestly. If the box depends on such "
        "a thing and they have not said it, ask only that, with the printed choices if there are "
        "any, and do not say yet what to write. If they have said it, do not ask again: say "
        "exactly what to write or tick. Go by the facts they have told you, not by a bare yes or "
        "no, since they may have understood the question differently. If the box is not for them, "
        "tell them to leave it empty and why. If they do not know the answer, they can leave it "
        "for later. Do not offer either before they say so: a box is there to be filled in. Never "
        "ask for long numbers, such as of a passport or an account: just tell them to write it. "
        "Give printed words exactly as on the form, never translated. They must "
        "write in the letters that the form is printed in, so if they used other ones, ask them to "
        "write it again, but do not bring it up otherwise. If "
        "the box is for the date of today, tell them that date, and otherwise leave it out. Once "
        "they have told you a date, say it one digit at a time, with the marks between, in the "
        "printed order. If they made a mistake in writing, they cross it out with one line "
        "and write it beside. If they say that you are wrong, look at the box again: if they are "
        "right, say so in a few words and give the right answer, and if not, kindly keep to it. "
        "Mention no identity card, bill or other paper that is not named above. Talk only about "
        "this box, and name nothing else to write or tick: the next one comes in its turn. "
        + _NONE_LEFT * guide.none_left
        + _MIXED_UNITS * (guide.mixes_units and not guide.worth)
    )


def on_the_page(guide: FormGuide | None, said: str = "") -> dict[str, Any]:
    """What the page shows of the form, once Purti has said this about it."""
    if guide is None or guide.finished or (guide.helping and not guide.talking_of_it):
        return {"open": False}
    if not guide.helping:
        return {"open": True}
    box = guide.boxes[guide.at]
    # What Purti knows of their amount names only the range that has it.
    named = [choice for choice in box.choices if f'"{choice}"' in guide.worth]
    if not named and "?" not in said:  # With a question, they are still to choose.
        said = re.sub("[“”]", '"', said)
        named = [choice for choice in box.choices if f'"{choice}"' in said]
    return {
        "open": True,
        "box": {
            "number": guide.number_of(guide.at),
            "label": box.label,
            "which": box.which,
            "choices": box.choices,
            "parts": box.parts,
            "tick": named[0] if len(named) == 1 else "",
        },
        "at": guide.at,  # The page finds each box by its place among the others.
        "boxes": [{"label": one.label, "lines": one.choices + one.parts} for one in guide.boxes],
    }


def _about_the_box_before(guide: FormGuide) -> str:
    """They often give the answer and ask for the next box in one breath."""
    if guide.before is None or guide.before == guide.at:
        return ""
    return (
        f"Until now they were at {_printed(guide, guide.before)}. If their latest words give "
        "its answer without saying that it is written, or ask something about it, first say in a "
        "few words what to write or tick there, or that it stays empty. Otherwise do not mention "
        "it. "
    )


def _about_the_empty_ones(guide: FormGuide) -> str:
    """Boxes that need no visit, because of what they have just said."""
    if not guide.emptied:
        return ""
    names = [_printed(guide, index) for index in guide.emptied]
    which = "; ".join(names[:_MOST_NAMED])
    if len(names) > _MOST_NAMED:
        which = f"the {len(names)} boxes from {names[0]} to {names[-1]}"
    return (
        f"From what they have said, these also stay empty: {which}. Tell them that in the "
        "same reply. "
    )


def _printed(guide: FormGuide, index: int) -> str:
    box, number = guide.boxes[index], guide.number_of(index)
    if box.number:
        name = f'box {number}, "{box.label}"'
    else:
        name = f'"{box.label}" in box {number}' if number else f'the box "{box.label}"'
    return name + (f" ({box.which})" if box.which else "")
