"""Breaks an empty form into its boxes, so that someone can be guided through it one at a time.

With the whole form in front of it, the model skipped boxes, lost its place, and took a rule about
other people for one about the person it was helping.
"""

import asyncio
import logging
import re
from collections import Counter
from itertools import pairwise

from pydantic import BaseModel

from .config import Settings
from .document_ai import AS_PRINTED, PAGE_BREAK
from .llm import chat, decide, decide_all

logger = logging.getLogger(__name__)

_MOST_LETTERS = 40_000
_FEWEST_NUMBERS = 4
_MOST_FOUND = 0.8
_MOST_REPEATED = 0.2
_LETTERS_AT_ONCE = 2200
_PIECES_IN_PARALLEL = 6
_QUESTIONS_AT_ONCE = 40
_LETTERS_OF_RULES = 700
_LONGEST_LABEL = 160
_START_OF_LABEL = 12
_ENOUGH_LETTERS = 40
_LONGEST_CELL = 60
_NEXT_FEW = 3
_COLUMNS = 7
_MOST_LOST = 0.2
_WORDS_IN_PRINT = 0.8
_TOKENS = 4000
_SECONDS = 30
_CELL = re.compile(r"\||[ \t]{4,}|☐|_{3,}|[.…]{4,}")
_WAITS = (0, 2)  # Before each try, since the usual reason is too many requests at once.
_LIKELY = 0.5

# "4. Date of birth", "(4) Date of birth", "4a. Why?" and "4.1 Details", at the start of a line or
# of a box in a table.
_ANY_NUMBER = r"(\d{1,2})(?:[.)][ \t]+|([ \t]?[a-h])[.)][ \t]+|((?:\.\d{1,2}){1,2})\.?[ \t]+)(?=\S)"
_NUMBER = re.compile(rf"(?:^|[|☐*]|[ \t]{{3,}})[ \t]*\(?{_ANY_NUMBER}", re.M)
# "3. Date of birth    4. Nationality" on one line. Only a number that is due counts here.
_WITHIN_A_LINE = re.compile(rf"(?<=\S)[ \t]+{_ANY_NUMBER}(?=[A-Z])")
_PRINTED_PAGE = re.compile(r"^\[Page (\d+)\]$", re.M)
# Document AI describes pictures and rows of empty squares in its own words.
_PICTURE = re.compile(
    r"(?:^|(?<=\f))[^\w\n\f]*(?:The|This) (?:image|picture|photo)\b[^\n\f]*", re.M
)
# A good place to cut a long form in two.
_START_OF_A_PART = re.compile(r"(?:(?:section|part)\s+)?(?:[A-Z]|\d{1,2})[.):]?\s+[^\W\d]", re.I)

_SENTENCE_END = re.compile(r"(?<=[^\d][.!?।])\s+(?=\S)")
_RULE = re.compile(r"\b(fill|field|column|item|box|row|question|point|no\.|nos)|भर|कॉलम|ತುಂಬ", re.I)

_IS_A_FORM = {
    "type": "choice",
    "instructions": "What is this document? Choose form if it has labelled boxes, lines or tick "
    "boxes in which the reader has to write their own details, and many are still empty. Choose "
    "other for a letter, a notice, a bill, an article, or a form that is already filled in.",
    "criteria": {"form": "a form for the reader to fill in", "other": "anything else"},
}

# A long form often comes with pages of guidance, and boxes were made of the examples there.
_WHAT_PAGE = {
    "type": "choice",
    "instructions": "This is one page of a form. What is it for?",
    "criteria": {
        "fill_in": "The person writes their own details on this page: it has empty lines, empty "
        "boxes or tick boxes for them, or is the place where they sign",
        "guidance": "The person only reads this page: it explains how to fill in the form, with "
        "examples, or lists codes, terms, fees, addresses or papers to enclose",
        "others": "Only somebody else writes on this page, such as an officer who certifies who "
        "the person is, a doctor, or the office",
    },
}
_NOT_TO_FILL_IN = 0.6

_OFFICE = re.compile(
    r"\b(?:official use|use only|office use)\b|to be filled (?:in|out) by the|कार्यालय|ಕಚೇರಿ", re.I
)
# The heading of a part that the office fills in, or gives back as a receipt.
_OFFICE_PART = re.compile(r"\b(?:office|official|bank)(?:['’]s)? use\b|\backnowledge?ment\b", re.I)
# Two views of the same question. Each alone misses some.
_WHOSE = (
    "A form has a column for the office beside the boxes of the applicant, and reading it mixed "
    "the two. One piece is: '{piece}'. Whose is it?",
    "Beside the applicant's box '{box}', this is printed: '{piece}'. It is either one more thing "
    "for the applicant to write, or a part of the column that the office fills in when it handles "
    "the form. Which?",
)
_OWNERS = {
    "applicant": "It asks the applicant for something about themselves, their family, their "
    "contact details, their own papers, their plans or their wishes.",
    "office": "Only the office can know it: the file or application number, the date and place "
    "where the form was handed in, a checklist of the papers enclosed with it, checks, the "
    "decision, what was granted and for how long, the officer.",
}
_LIKELY_THE_OFFICE = 0.4
_SIDE_BY_SIDE = re.compile(r"\||[ \t]{4,}")
_LONGEST_PIECE = 200
_SHORTEST_NOTE, _LONGEST_NOTE = 15, 300

_PROMPT = """You prepare paper forms so that a voice assistant can guide an elderly person through \
them, one question at a time. Below is a part of a form as it was read from paper. List every \
question in it that the person answers, in the printed order, one per line, like this:

number | label | which | type | choices or lines | only if | meaning

- number: as printed before the label, such as 4 or 2a. Else -
- label: the printed words of the question or blank, copied exactly, without the underscores.
- which: only if the label alone does not tell whose or which one it is ("Phone" or "Name of \
employer" that comes again, or "If yes, date"): at most five English words, such as "of the \
landlord" or "of the accident". Else -
- type: write (one blank), tick (tick boxes), table (the same is written again in each row), sign.
- choices or lines: for tick, all the printed choices, separated by ; . For a table, its columns. \
For write, the printed names of the blanks if they make up one answer, such as Make; Model; Year. \
Else -
- only if: the printed words that limit this question to some people or cases, such as "if any" or \
"only for minors". Also when the label itself is a statement that is true only for some, such as \
"I already have a permit": then copy that. Repeat it for each question that it goes for. Else -
- meaning: what it asks, in simple English and at most 15 words. Explain hard or official words. \
Make up no example and assume nothing about the person.

One line of the form can hold several questions: "Phone ____ City ____" is two. Several lines can \
be one question: its tick boxes often go on over the next lines, and a tick box is never a \
question of its own. The same amount or detail with one blank for each currency, unit or language \
to choose from is one question too: its label is the printed heading of those blanks, and they are \
its lines. A blank that belongs to one tick box, such as "Other: ____", is one of its \
choices. If tick boxes have no question before them, the label is the first of them, and the \
choices are all of them. A number over many different questions is a heading, not a question.
Before the first question of each part of the form, write its printed heading after a #.
Leave out instructions, lists of papers to enclose, statements that they only agree to, and page \
numbers. Leave out everything that the office fills in, which is often printed in a column beside \
the questions, such as the application number, where it was handed in, checks, the decision and \
the receipt that it gives back. Write nothing else. If there is no question in this part, write \
only -

Example:
2. About you
Name: ______ Married? Yes No Children ____ | File No ____
3. Work | Farmer | Driver
| Retired | Other ____
gives
# 2. About you
- | Name | - | write | - | - | Your full name.
- | Married? | - | tick | Yes; No | - | Whether you have a husband or wife.
- | Children | - | write | - | - | How many children you have.
3 | Work | - | tick | Farmer; Driver; Retired; Other | - | What kind of work you do."""


_SKIPPED = """These printed words are not in your list:
{words}
Write the whole list again in the same format. Add those that the person has to fill in, each at \
its place, and leave out what the office fills in."""


class Box(BaseModel):
    number: str = ""  # As printed. Empty if it has none.
    label: str
    which: str = ""  # Which one it is, if the same label comes more than once.
    section: str = ""  # The heading above it.
    parts: list[str] = []  # The lines to write on, if there are several.
    choices: list[str] = []
    is_table: bool = False
    only_if: str = ""  # The printed words that limit it to some people.
    meaning: str = ""
    note: str = ""  # What is printed in brackets right after the label, word for word.
    rule: str = ""  # What the top of the form says about this box by its number, word for word.


async def read_form(settings: Settings, text: str) -> list[Box]:
    """The boxes to fill in, in order. Empty if this is not a form that is still to be filled in."""
    as_read, _, as_printed = _PICTURE.sub("", text).partition(AS_PRINTED)
    pages = _with_lost_pages(as_read, as_printed)
    kind = await decide(settings, {"document": "\n".join(pages)[:4000]}, _IS_A_FORM)
    if kind["form"] < _LIKELY:
        return []
    pages, as_printed = await _to_fill_in(settings, pages, as_printed)
    as_read, as_printed = (
        _once(_PRINTED_PAGE.sub("\n", part))[:_MOST_LETTERS]
        for part in ("\n".join(pages), as_printed)
    )
    front, numbered = _best_numbered(as_read, as_printed)
    # Only a column beside the boxes. Elsewhere, the office has a part of its own.
    has_office = bool(_OFFICE.search("\n".join(numbered.values())))
    if has_office:
        numbered = await _without_the_office(settings, as_read, numbered)
    a_few = asyncio.Semaphore(_PIECES_IN_PARALLEL)

    async def boxes_in(text: str, numbered: dict[str, str]) -> list[Box]:
        async def one(piece: str) -> list[Box | str]:
            async with a_few:
                return await _boxes_in(settings, piece, look_again=not has_office)

        return _joined(await asyncio.gather(*map(one, _pieces(text))), numbered)

    boxes = await boxes_in("\n".join((front, *numbered.values())), numbered)
    # What is still missing after a second look is mostly nothing to fill in.
    runs = _left_out(boxes, numbered)
    again = await asyncio.gather(*(boxes_in("\n".join(run.values()), run) for run in runs))
    for run, more in zip(runs, again, strict=True):
        boxes = _with(boxes, more, next(iter(run)), numbered)
    rules = _SENTENCE_END.split(" ".join(front[-_LETTERS_OF_RULES:].split()))
    for box in boxes:
        number = re.match(r"\D{0,9}(\d{1,2})\b", box.number or box.section)
        if numbered and number:
            # A model turned such a rule round, and told everyone else to leave the box empty.
            box.rule = " ".join(
                rule for rule in rules if _RULE.search(rule) and int(number[1]) in _numbers_in(rule)
            )
    return boxes


async def _to_fill_in(
    settings: Settings, pages: list[str], as_printed: str
) -> tuple[list[str], str]:
    """Both copies without the pages that the person does not write on."""

    async def is_theirs(page: str) -> bool:
        if not _letters(page):
            return False
        return (await decide(settings, {"page": page[:4000]}, _WHAT_PAGE))[
            "fill_in"
        ] >= _NOT_TO_FILL_IN

    if len(pages) == 1:
        return pages, as_printed
    try:
        theirs = await asyncio.gather(*map(is_theirs, pages))
    except Exception as error:
        logger.warning("Could not sort the pages of a form: %s", type(error).__name__)
        return pages, as_printed
    if not any(theirs):
        return pages, as_printed
    first, *copies = _PRINTED_PAGE.split(as_printed)
    kept = [
        f"[Page {number}]{page}"
        for number, page in zip(copies[::2], copies[1::2], strict=True)
        if int(number) > len(pages) or theirs[int(number) - 1]
    ]
    return [page for page, is_one in zip(pages, theirs, strict=True) if is_one], first + "".join(
        kept
    )


def _with_lost_pages(as_read: str, as_printed: str) -> list[str]:
    """Some pages are read as a picture, and then most of their words are only in the other copy."""
    pages = as_read.split(PAGE_BREAK)
    copies = _PRINTED_PAGE.split(as_printed)[1:]
    for number, page in zip(copies[::2], copies[1::2], strict=True):
        at = int(number) - 1
        words = [_letters(piece) for piece in re.split(r"\s{2,}|\n", page)]
        words = [piece for piece in words if len(piece) > 3]
        lost = [piece for piece in words if at < len(pages) and piece not in _letters(pages[at])]
        if len(lost) > _MOST_LOST * len(words):
            pages[at] = page
    return pages


def _once(text: str) -> str:
    """Without lines that were read twice in a row. The second time often has more."""
    lines = [line for line in text.splitlines() if line.strip()]
    return "\n".join(
        line
        for line, after in pairwise([*lines, ""])
        if len(_letters(line)) < 10 or _letters(line) != _letters(after)
    )


def _best_numbered(as_read: str, as_printed: str) -> tuple[str, dict[str, str]]:
    """What comes before the first number, and the words of each numbered box."""
    numbered, printed = _numbered(as_read), _numbered(as_printed)
    if not numbered and not printed:
        return as_read, {}
    best, text = (printed, as_printed) if len(printed) > len(numbered) else (numbered, as_read)
    front = text[: text.index(next(iter(best.values())))]
    if best is numbered:
        return front, numbered
    # Reading a crowded form can lose a number, and then the box before it seems to have the words
    # of both. The same page as printed may still have it.
    after = dict(pairwise(printed))
    whole = {number: words for number, words in numbered.items() if after.get(number) in numbered}
    if numbered:
        front = as_read[: as_read.index(next(iter(numbered.values())))]
    return front, printed | whole


def _numbered(text: str) -> dict[str, str]:
    """The words of each box, if the form numbers its boxes from 1 without starting over."""
    marks = list(_NUMBER.finditer(text))
    known = {_number_of(mark) for mark in marks}
    for line in re.finditer(r".+", text):
        before = {int(mark[1]) for mark in marks if line.start() <= mark.start(1) < line.end()}
        for mark in _WITHIN_A_LINE.finditer(text, *line.span()):
            main = int(mark[1])
            if _number_of(mark) not in known and before & {main, main - 1}:
                marks.append(mark)
                before.add(main)
    marks.sort(key=lambda mark: mark.start(1))
    found = {int(mark[1]) for mark in marks}
    last = 0
    for number in sorted(found):
        if len({one for one in found if one <= number}) >= _MOST_FOUND * number:
            last = number
    marks = [mark for mark in marks if 0 < int(mark[1]) <= last]
    repeated = len(marks) - len({_number_of(mark) for mark in marks})
    if last < _FEWEST_NUMBERS or repeated > _MOST_REPEATED * last:
        return {}
    ends = [mark.start() for mark in marks[1:]] + [len(text)]
    words: dict[str, str] = {}
    for mark, end in zip(marks, ends, strict=True):
        words.setdefault(_number_of(mark), text[mark.start() : end].strip(" |\n"))
    return dict(sorted(words.items(), key=lambda box: _main(box[0])))


def _number_of(mark: re.Match) -> str:
    return mark[1] + (mark[2] or "").strip() + (mark[3] or "")


def _main(number: str) -> int:
    return int(re.match(r"\d+", number)[0])


def _numbers_in(rule: str) -> set[int]:
    """The boxes that a rule names, such as "1–3" or "7 and 8"."""
    ranges = re.findall(r"(\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})", rule)
    named = {number for first, last in ranges for number in range(int(first), int(last) + 1)}
    return named | {int(number) for number in re.findall(r"(?<!\d)\d{1,2}(?!\d)", rule)}


def _pieces(text: str) -> list[str]:
    """Parts small enough that the model does not skip anything, cut where a new part begins."""
    pieces = [""]
    for line in text.splitlines():
        length = len(pieces[-1])
        starts = _START_OF_A_PART.match(line.strip()) or line.isupper()
        if length + len(line) > _LETTERS_AT_ONCE or (length > _LETTERS_AT_ONCE / 2 and starts):
            pieces.append("")
        pieces[-1] += line + "\n"
    return [piece for piece in pieces if _letters(piece)]


async def _boxes_in(settings: Settings, piece: str, look_again: bool) -> list[Box | str]:
    """The boxes of one piece, with the headings between them."""
    settings = settings.model_copy(
        update={
            "litellm_model": settings.litellm_form_model,
            "litellm_reasoning_effort": None,
            "litellm_fallback_model": settings.litellm_structured_model,
        }
    )
    messages = [{"role": "system", "content": _PROMPT}, {"role": "user", "content": piece}]
    found: list[Box | str] = []
    for wait in _WAITS:
        await asyncio.sleep(wait)
        try:
            reply = await chat(settings, messages, max_tokens=_TOKENS, timeout=_SECONDS)
            found = _listed(reply, piece)
            if look_again and (skipped := _skipped(found, piece)):
                messages += [
                    {"role": "assistant", "content": reply},
                    {"role": "user", "content": _SKIPPED.format(words="\n".join(skipped))},
                ]
                reply = await chat(settings, messages, max_tokens=_TOKENS, timeout=_SECONDS)
                again = _listed(reply, piece)
                found = again if len(again) > len(found) else found
            return found
        except Exception as error:
            # Log the type only: details can contain the form.
            logger.warning("Could not read part of a form: %s", type(error).__name__)
            messages = messages[:2]
            if found:
                return found
    return []


def _listed(reply: str, piece: str) -> list[Box | str]:
    return [box for line in reply.splitlines() if (box := _parsed(line, piece))]


def _skipped(found: list[Box | str], piece: str) -> list[str]:
    """Short printed labels that are nowhere in the list, though others on their line are."""
    listed = [
        _letters(words)
        for one in found
        for words in (
            [one] if isinstance(one, str) else [one.label, one.only_if, *one.parts, *one.choices]
        )
    ]
    everything = "|".join(listed)
    skipped = []
    for line in piece.splitlines():
        cells = [cell.strip(" _.…:*☐") for cell in _CELL.split(line)]
        cells = [cell for cell in cells if len(_letters(cell)) > 2]
        missing = [
            cell
            for cell in cells
            if len(cell) <= _LONGEST_CELL
            and _letters(cell) not in everything
            and not any(one and one in _letters(cell) for one in listed)
        ]
        if missing and len(missing) < len(cells):
            skipped += missing
    return skipped


def _parsed(line: str, piece: str) -> Box | str | None:
    """One line of the model's list. Only what is really printed is kept."""
    if line.startswith("#"):
        heading = line.strip("# ")
        return heading if _letters(heading) and _is_printed(heading, piece) else None
    cells = [cell.strip() for cell in line.split(" | ")]
    if len(cells) < 5:
        return None
    if len(cells) == _COLUMNS - 1:
        cells.insert(-1, "-")  # The condition is what it leaves out, as most boxes have none.
    number, label, which, kind, choices, only_if, meaning, *_ = (*cells, "-", "-")
    number, label, which, only_if, meaning = (
        "" if cell == "-" else cell for cell in (number, label, which, only_if, meaning)
    )
    label = re.sub(r"[_…]{2,}|\.{4,}", "", label).strip(" :|☐*")
    # A table under a heading often has no name of its own.
    if not _is_printed(label, piece) or not (_letters(label) or kind == "table"):
        return None
    if mark := re.match(_ANY_NUMBER, label):
        number, label = _number_of(mark), label[mark.end() :]
    number = number.strip(" .()").replace(" ", "")
    # The model likes to count for itself. A letter alone, such as (a), is a part of a numbered box.
    printed = rf"(?<!\d){'[ ]?'.join(map(re.escape, number))}[\s.)]"
    if not re.match(r"\d", number) or not re.search(printed, piece):
        number = ""
    listed = dict.fromkeys(
        words
        for one in choices.split(";")
        if _letters(words := re.sub(r"[_…]{2,}|\.{4,}", "", one).strip(" :|☐"))
        and _is_printed(words, piece)
        and (kind == "tick" or _letters(words) != _letters(label))
    )
    return Box(
        number=number,
        label=label[:_LONGEST_LABEL],
        which=which,
        choices=list(listed) if kind == "tick" else [],
        parts=list(listed) if kind != "tick" else [],
        is_table=kind == "table",
        only_if=only_if if _is_printed(only_if, piece) else "",
        meaning=meaning,
        note=_note_beside(label, piece),
    )


def _note_beside(label: str, piece: str) -> str:
    """A model that only read "for individuals" told a married woman to leave out her father."""
    words = r"\W+".join(map(re.escape, re.findall(r"\w+", label)))
    note = re.search(
        rf"(?<!\w){words}\W{{0,3}}\(([^()\n]{{{_SHORTEST_NOTE},{_LONGEST_NOTE}}})\)", piece
    )
    return " ".join(note[1].split()) if words and note else ""


def _is_printed(words: str, piece: str) -> bool:
    """Whether nearly all these words are in the piece. Columns can put others in between."""
    printed = set(_words(piece))
    asked = _words(words)
    return sum(word in printed for word in asked) >= _WORDS_IN_PRINT * len(asked)


def _joined(found: list[list[Box | str]], numbered: dict[str, str]) -> list[Box]:
    """One list, in which each box has the heading above it and its printed number."""
    boxes: list[Box] = []
    heading = ""
    for one in (one for piece in found for one in piece):
        if isinstance(one, str):
            heading = one
        elif (one.label or heading) and not _OFFICE_PART.search(heading):
            box = one.model_copy(update={"section": heading, "label": one.label or heading})
            if not one.label and (mark := re.match(_ANY_NUMBER, heading)):
                box.number, box.label = _number_of(mark), heading[mark.end() :]
            boxes.append(box)
    alike = Counter((box.section, box.label, box.which) for box in boxes)
    seen: Counter = Counter()
    for box in boxes:
        same = (box.section, box.label, box.which)
        seen[same] += 1
        if alike[same] > 1:
            box.which = f"{box.which}, number {seen[same]}".strip(", ")
    if len({box.section for box in boxes}) == 1 and boxes[0].section != boxes[0].label:
        boxes = [box.model_copy(update={"section": ""}) for box in boxes]  # The form's own title.
    given: set[str] = set()
    due = list(numbered.items())
    for box in boxes:
        if box.number in numbered:
            due = due[next((at for at, one in enumerate(due) if one[0] == box.number), -1) + 1 :]
        elif not box.number and (start := _letters(box.label)[:_ENOUGH_LETTERS]):
            named = (
                at
                for at, one in enumerate(due[:_NEXT_FEW])
                if _letters(_label_in(one[1])).startswith(start)
            )
            if (at := next(named, None)) is not None:
                box.number = due[at][0]
                due = due[at + 1 :]
        if box.number in given:
            # Several blanks under one number.
            box.which, box.number = box.which or f"in box {box.number}", ""
        elif box.number:
            given.add(box.number)
        heading = _letters(_label_in(box.section))
        if heading and heading.startswith(_letters(box.label)[:_ENOUGH_LETTERS]):
            # The heading is the question itself, so its number belongs to the box.
            if (mark := re.match(_ANY_NUMBER, box.section)) and _number_of(mark) not in given:
                box.number = box.number or _number_of(mark)
                given.add(box.number)
            box.section = ""
    _give_missed_numbers(boxes, numbered)
    for box in boxes:
        if not re.search(r"[^\W\d]", box.section):
            box.section = ""  # Only a number.
    # A numbered part ends where a later number begins, also if that has no heading of its own.
    over = ""
    for box in boxes:
        part = re.match(_ANY_NUMBER, box.section)
        if part and box.number and _main(box.number) > int(part[1]):
            over = box.section
        if box.section == over:
            box.section = ""
    return boxes


def _give_missed_numbers(boxes: list[Box], numbered: dict[str, str]) -> None:
    """A number can stand over several blanks. The first of them has it, as they look for that."""
    order = list(numbered)
    have = {box.number for box in boxes}
    have |= {_number_of(mark) for box in boxes if (mark := re.match(_ANY_NUMBER, box.section))}
    last = -1
    for box in boxes:
        if box.number in numbered:
            last = order.index(box.number)
        elif not box.number and last + 1 < len(order) and order[last + 1] not in have:
            start = _letters(box.label)[:_ENOUGH_LETTERS]
            if start and start in _letters(numbered[order[last + 1]]):
                last += 1
                box.number = order[last]


def _label_in(words: str) -> str:
    return " ".join(re.sub(rf"^\W*{_ANY_NUMBER}", "", words).split())


def _place(box: Box, order: dict[str, int]) -> int | None:
    """Where the number of the box, or of the heading above it, comes on the form."""
    heading = re.match(_ANY_NUMBER, box.section)
    return order.get(box.number, order.get(_number_of(heading)) if heading else None)


def _left_out(boxes: list[Box], numbered: dict[str, str]) -> list[dict[str, str]]:
    """The numbered boxes that the model skipped. Those next to each other are together."""
    order = {number: at for at, number in enumerate(numbered)}
    have = {_place(box, order) for box in boxes}
    labels = [_letters(words) for box in boxes for words in (box.label, box.which)]
    labels = [label for label in labels if len(label) >= _START_OF_LABEL]
    runs: list[dict[str, str]] = [{}]
    for number, words in numbered.items():
        if order[number] in have or any(label in _letters(words) for label in labels):
            runs.append({})
        else:
            runs[-1][number] = words
    return [run for run in runs if run]


def _with(boxes: list[Box], more: list[Box], first: str, numbered: dict[str, str]) -> list[Box]:
    """`more` begins with the box `first`, and goes before the boxes that come after that."""
    order = {number: at for at, number in enumerate(numbered)}
    places = [_place(box, order) for box in boxes]
    later = (at for at, place in enumerate(places) if place is not None and place > order[first])
    at = next(later, len(boxes))
    return [*boxes[:at], *more, *boxes[at:]]


async def _without_the_office(
    settings: Settings, form: str, numbered: dict[str, str]
) -> dict[str, str]:
    """The same boxes without what the office fills in beside them."""
    lines = [
        [piece.strip() for piece in _SIDE_BY_SIDE.split(line) if piece.strip()]
        for words in numbered.values()
        for line in words.splitlines()
    ]
    beside = [
        (line[0], piece)
        for line in lines
        for piece in line[1:]
        if len(piece) > 1 and not _NUMBER.match(piece)
    ]
    questions = {
        f"{number}-{view}": {
            "type": "choice",
            "instructions": words.format(box=box[:_LONGEST_PIECE], piece=piece[:_LONGEST_PIECE]),
            "criteria": _OWNERS,
        }
        for number, (box, piece) in enumerate(beside)
        for view, words in enumerate(_WHOSE)
    }
    keys = list(questions)
    groups = [keys[at : at + _QUESTIONS_AT_ONCE] for at in range(0, len(keys), _QUESTIONS_AT_ONCE)]
    state = {"form": form[:1500]}
    try:
        answers = await asyncio.gather(
            *(decide_all(settings, state, {key: questions[key] for key in keys}) for keys in groups)
        )
    except Exception as error:
        logger.warning("Could not tell the parts for the office: %s", type(error).__name__)
        return numbered
    offices = {
        beside[int(key.split("-")[0])][1]
        for group in answers
        for key, one in group.items()
        if one["office"] >= _LIKELY_THE_OFFICE
    }

    def without(words: str) -> str:
        for piece in sorted(offices, key=len, reverse=True):
            # Only beside something else: the same words can also start a box.
            words = re.sub(
                rf"(\||[ \t]{{4,}})[ \t]*{re.escape(piece)}(?=\s*(?:\||\n|$|\s{{4}}))", "", words
            )
        return words

    return {number: without(words) for number, words in numbered.items()}


def _words(text: str) -> list[str]:
    # Not \w, which leaves out the vowel signs of Indian scripts.
    return re.findall(r"[^\s\W]+|[^\x00-\x7f–—’‘“”…☐|•]+", text.lower())


def _letters(text: str) -> str:
    return "".join(char for char in text.lower() if char.isalnum())
