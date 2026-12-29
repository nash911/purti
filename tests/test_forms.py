"""Forms: taking them apart, and keeping the place while someone fills one in."""

import pytest

from purti_shared import forms
from purti_shared.config import Settings
from purti_shared.db import ResilientStore
from purti_shared.document_ai import AS_PRINTED, PAGE_BREAK
from purti_shared.forms import Box, read_form
from worker import amounts, form_filling
from worker.amounts import range_of
from worker.form_filling import FormGuide, about_the_form, follow, on_the_page
from worker.session import papers_of, reminder
from worker.state import Call

FORM = """Senior card. Family members of officers shall not fill in 3.
1. Name | File number:
2. Date of birth (DD-MM-YYYY)
3. Work ☐ Retired ☐ Working because only that counts
4. Guardian, if any
5. Address | Telephone no."""


@pytest.fixture
def replies(monkeypatch):
    """What the model lists, by a word of the piece it is given. The office's column is known."""
    given: dict[str, str] = {}
    given_pieces: list[str] = []

    async def decide(*_):
        return {"form": 0.9, "other": 0.1}

    async def decide_all(_settings, _state, questions):
        return {
            key: {"office": 0.9 if "'File number:'" in one["instructions"] else 0.1}
            for key, one in questions.items()
        }

    async def chat(_settings, messages, **_):
        given_pieces.append(messages[1]["content"])
        asked = messages[-1]["content"]
        return next((reply for word, reply in given.items() if word in asked), "-")

    async def no_wait(_):
        pass

    monkeypatch.setattr(forms, "decide", decide)
    monkeypatch.setattr(forms, "decide_all", decide_all)
    monkeypatch.setattr(forms, "chat", chat)
    monkeypatch.setattr(forms.asyncio, "sleep", no_wait)
    given["pieces"] = given_pieces  # Never a word of a form.
    return given


async def test_only_what_is_printed_is_kept(replies):
    replies["Senior card"] = """- | Name | - | write | - | if married | Your full name.
7 | Date of birth (DD-MM-YYYY) | - | write | - | - | -
3 | Work | - | tick | Retired; Working; Cash | - | -
- | Aadhaar number | - | write | - | - | -
4 | Guardian, if any | - | write | - | if any | -
5 | Address | - | write | - | - | -
5 | Telephone no. | - | write | - | - | -"""
    found = await read_form(Settings(), FORM)
    assert [one.number for one in found] == ["1", "2", "3", "4", "5", ""]
    assert found[0].only_if == "" and found[3].only_if == "if any"
    assert found[2].choices == ["Retired", "Working"] and "officers shall not" in found[2].rule
    assert found[5].label == "Telephone no." and found[5].which == "in box 5"


async def test_a_numbered_box_that_was_missed_is_looked_at_again(replies):
    replies["Senior card"] = "1 | Name | - | write | - | - | -\n5 | Address | - | write | - | - | -"
    replies["2. Date"] = "2 | Date of birth (DD-MM-YYYY) | - | write | - | - | -"
    found = await read_form(Settings(), FORM)
    assert [one.number for one in found] == ["1", "2", "5"]


async def test_the_office_column_is_left_out_but_not_for_a_word_that_only_looks_like_it(replies):
    await read_form(Settings(), FORM.replace("File number:", "For office use | File number:"))
    assert all("File number" not in piece for piece in replies["pieces"])
    replies["pieces"].clear()
    await read_form(Settings(), FORM)
    assert "File number" in replies["pieces"][0]


async def test_a_column_that_was_left_out_does_not_turn_the_meaning_into_a_condition(replies):
    replies["Senior card"] = "3 | Work | - | tick | Retired; Working | Work"
    (found,) = await read_form(Settings(), "Senior card\nWork ☐ Retired ☐ Working")
    assert found.only_if == "" and found.meaning == "Work"


async def test_the_same_label_twice_says_which_one_it_is(replies):
    replies["Landlord"] = """# Landlord
- | Phone | - | write | - | - | -
# Employer
- | Phone | - | write | - | - | -
- | Reason | - | write | - | - | -
- | Reason | - | write | - | - | -"""
    text = "Landlord\nPhone ____\nEmployer\nPhone ____\nReason ____\nReason ____"
    found = await read_form(Settings(), text)
    assert [one.section for one in found] == ["Landlord", "Employer", "Employer", "Employer"]
    assert [one.which for one in found] == ["", "", "number 1", "number 2"]
    assert not any(one.number for one in found)


async def test_a_page_that_was_read_as_a_picture_comes_from_the_print(replies):
    pages = ["Name ____\n*The image shows a stamp.", "The image shows a table."]
    printed = "[Page 2]\nPrevious work ____\nReason for leaving ____"
    await read_form(Settings(), f"{PAGE_BREAK.join(pages)}\n\n{AS_PRINTED}\n{printed}")
    (piece,) = replies["pieces"]
    assert "Name" in piece and "Reason for leaving" in piece and "stamp" not in piece


@pytest.fixture
def answers(monkeypatch):
    given: dict[str, dict[str, float]] = {}

    async def decide_all(_settings, _state, questions):
        nothing = dict.fromkeys(
            ("finished", "later", "something_else", "next", "asks", "yes", "other"), 0.0
        )
        given.setdefault("matter", {"form": 1.0})
        return {key: nothing | {"here": 0.1} | given.get(key, {}) for key in questions}

    async def chat(*_, **__):
        return given.get("empty", "-\n-")

    monkeypatch.setattr(form_filling, "decide_all", decide_all)
    monkeypatch.setattr(form_filling, "chat", chat)
    return given


def guide(at: int, done: set[int]) -> FormGuide:
    boxes = [Box(number=str(number), label=f"Label {number}") for number in range(1, 6)]
    return FormGuide(boxes, helping=True, at=at, done=done, talking_of_it=True)


async def test_the_place_moves_on_only_when_a_box_is_surely_finished(answers):
    at_two = guide(1, {0})
    answers["about"] = {"finished": 0.5}
    assert (await follow(Settings(), at_two, "Write it down.", "Why?")).at == 1
    answers["about"] = {"finished": 0.8}
    after = await follow(Settings(), at_two, "Write it down.", "Done, what next?")
    assert (after.at, after.done, after.moved) == (2, {0, 1}, True)
    assert at_two.done == {0}  # They may still say more, so nothing is changed in place.


async def test_a_box_that_was_skipped_comes_back(answers):
    answers["about"] = {"finished": 0.9}
    answers["box_1"] = {"asks": 0.9}
    back = await follow(Settings(), guide(3, {0, 2}), "Write it.", "Done, but what of 2?")
    assert (back.at, back.done) == (1, {0, 2, 3})
    answers.pop("box_1")
    assert (await follow(Settings(), back, "Write it.", "Done")).at == 4


async def test_a_box_left_for_later_comes_back_at_the_end(answers):
    answers["about"] = {"later": 0.9}
    after = await follow(Settings(), guide(3, {0, 1, 2}), "Write it.", "Later, please")
    assert (after.at, after.done, after.later) == (4, {0, 1, 2}, {3})
    answers["about"] = {"finished": 0.9}
    back = await follow(Settings(), after, "Write it.", "Done")
    assert back.at == 3 and not back.finished and "left it for later" in about_the_form(back)
    assert (await follow(Settings(), back, "Write it.", "Done")).finished
    answers["about"], answers["back"] = {}, {"yes": 0.9}
    assert (await follow(Settings(), after, "Write it.", "Back to that one")).at == 3


async def test_a_form_that_was_put_away_stays_away_until_they_come_back(answers):
    answers["matter"] = {"form": 0.0, "stop": 0.9}
    away = await follow(Settings(), guide(1, {0}), "Write it.", "Let us stop the form")
    assert (away.at, away.talking_of_it) == (1, False)
    assert "Say nothing about it" in about_the_form(away) and "What it" not in about_the_form(away)
    # Without this, a phone number for a repair shop was taken for one on the form.
    answers["matter"], answers["about"] = {"form": 1.0}, {"finished": 0.9}
    answers["returns"] = {"elsewhere": 0.9}
    still = await follow(Settings(), away, "What is your number?", "It is 123")
    assert (still.at, still.done, still.talking_of_it) == (1, {0}, False)
    answers["returns"] = {"goes_on": 0.9}
    back = await follow(Settings(), still, "They come at ten.", "Now the form again")
    assert (back.at, back.done, back.talking_of_it, back.moved) == (1, {0}, True, True)


async def test_leaving_one_box_for_later_does_not_put_the_form_away(answers):
    answers["matter"], answers["about"] = {"form": 0.2, "stop": 0.8}, {"later": 0.9}
    after = await follow(Settings(), guide(1, {0}), "Write it.", "Leave this one for later")
    assert (after.at, after.later, after.talking_of_it) == (2, {1}, True)


async def test_a_second_look_finds_the_box_that_they_mean(answers):
    answers["another"] = {"yes": 0.9}
    answers["wanted"] = {"box_3": 0.2, "box_4": 0.15}  # Several nearly fit.
    answers["which"] = {"box_4": 0.6, "box_3": 0.3}
    words = "Where does my pension go?"
    assert (await follow(Settings(), guide(1, {0}), "Write it.", words)).at == 4
    answers["which"] = {"none": 0.9}
    assert (await follow(Settings(), guide(1, {0}), "Write it.", words)).at == 1


async def test_what_they_do_not_have_settles_the_boxes_about_it(answers):
    answers["lacks"] = {"yes": 0.9}
    answers["empty"] = "job, since 1998\n2, 3, 40"
    after = await follow(Settings(), guide(1, {0}), "Who employs you?", "I have no job")
    assert (after.at, after.emptied, after.done) == (1, [2, 3], {0, 2, 3})
    assert "Label 3" in about_the_form(after)


async def test_what_was_not_known_in_time_still_counts_with_their_next_words(answers, monkeypatch):
    known = form_filling.asyncio.Event()

    async def slow_chat(*_, **__):
        await known.wait()
        return "representative\n2, 3"

    monkeypatch.setattr(form_filling, "chat", slow_chat)
    monkeypatch.setattr(form_filling, "_SECONDS_LONGER", 0)
    answers["lacks"], answers["about"] = {"yes": 0.9}, {"finished": 0.9}
    after = await follow(Settings(), guide(0, set()), "Is there one?", "No, what next?")
    assert (after.at, after.emptied) == (1, [])
    known.set()
    await form_filling.asyncio.wait({after.pending})
    answers["lacks"] = {}
    later = await follow(Settings(), after, "Write it.", "Done")
    assert (later.at, later.emptied, later.pending) == (4, [2, 3], None)


async def test_a_likely_name_is_not_enough_to_jump_to_another_box(answers):
    answers["wanted"] = {"box_3": 0.9}
    assert (await follow(Settings(), guide(1, {0}), "Write it.", "Say it again")).at == 1
    answers["another"] = {"yes": 0.9}
    assert (await follow(Settings(), guide(1, {0}), "Write it.", "And the fourth?")).at == 3


async def test_an_amount_in_another_currency_is_worked_out_and_put_into_its_range(
    answers, monkeypatch
):
    replies = ["30000 | - | USD", "30000 | INR | USD"]

    async def chat(*_, **__):
        return replies.pop(0)

    async def rates():
        return {"usd": 1.0, "inr": 90.0}

    monkeypatch.setattr(amounts, "chat", chat)
    monkeypatch.setattr(amounts, "rates_of_today", rates)
    answers["amount"], answers["about"] = {"yes": 0.9}, {"finished": 0.9}
    at_ranges = guide(1, {0})
    at_ranges.boxes[1].choices = ["Less than USD 10,000", "USD 10,001 - 40,000"]
    asked = await follow(Settings(), at_ranges, "Which one?", "I wrote 30,000")
    assert asked.at == 1 and "or rupees" in about_the_form(asked)
    after = await follow(Settings(), asked, "Rupees or dollars?", "Rupees")
    assert after.at == 1 and '"Less than USD 10,000", so that is' in about_the_form(after)
    assert "10,001" not in about_the_form(after)
    answers["amount"] = {}
    assert (await follow(Settings(), after, "Tick it.", "Done")).at == 2
    answers["about"] = {"later": 0.9}
    left = await follow(Settings(), after, "Tick it.", "Let us do this one later")
    assert (left.at, left.later) == (2, {1})


@pytest.mark.parametrize(
    "number, chosen",
    [(0, 0), (15000, 0), (15001, 1), (40000, 1), (40001, None), (70001, 2)],
)
def test_a_range_is_found_however_its_thousands_are_printed(number, chosen):
    choices = ["Less than SEK 15 000", "SEK 15 001 - 40,000", "Over 70.000", "I have none"]
    assert range_of(choices, number) == ("" if chosen is None else choices[chosen])


async def test_units_of_time_need_no_rates():
    assert await amounts.convert(10, "years", "months") == 120


async def test_going_back_when_nothing_was_left_stays_and_asks(answers):
    answers["back"], answers["about"] = {"yes": 0.9}, {"later": 0.9}
    after = await follow(Settings(), guide(1, {0}), "Write it.", "Back to the one I left")
    assert after.at == 1 and not after.later and "you know of none" in about_the_form(after)


async def test_a_number_that_is_finished_closes_all_its_blanks(answers):
    at_first = guide(0, set())
    at_first.boxes[1].number = ""
    answers["box_0"] = {"finished": 0.9}
    assert (await follow(Settings(), at_first, "Write it.", "Number 1 is done")).at == 2
    amount = await follow(Settings(), guide(1, set()), "How much?", "From 25,001 to 40,001")
    assert amount.done == set()  # The end of an amount is no box number.


def test_purti_sees_only_the_box_they_are_at():
    call = Call("c", "s", "en-IN", ResilientStore(None), "e")
    call.papers = ["All the words of the form"]
    call.form = guide(1, {0})
    assert papers_of(call) == ""
    assert 'box 2, "Label 2"' in reminder(call) and "Label 3" not in reminder(call)
    call.paper_news = "Tell them what it is."
    assert "Tell them what it is." not in reminder(call) and call.paper_news_given
    call.form.talking_of_it = False
    assert "All the words" in papers_of(call)


def test_a_box_without_a_number_is_never_given_one():
    without = guide(1, {0})
    without.boxes[1].number = ""
    assert '"Label 2" in box 1' in about_the_form(without)
    without.boxes[0].number = ""
    assert "which has no number" in about_the_form(without)
    assert "which has no number" not in about_the_form(guide(1, {0}))


def test_purti_offers_help_and_knows_when_a_form_is_done():
    assert "one box at a time" in about_the_form(FormGuide(guide(0, set()).boxes))
    assert "every box" in about_the_form(guide(4, {0, 1, 2, 3, 4}))


def test_the_page_shows_the_box_they_are_at():
    income = Box(label="Income", choices=["Less than 25 000", "More than 25 000"])
    form = FormGuide([income, Box(label="Name"), Box(label="Name")])
    assert on_the_page(form) == {"open": True}  # They have not asked for help with it yet.
    form.helping = form.talking_of_it = True
    assert on_the_page(form)["box"]["tick"] == ""
    form.at = 2
    shown = on_the_page(form)
    assert (shown["box"]["label"], shown["at"], len(shown["boxes"])) == ("Name", 2, 3)
    form.talking_of_it = False
    assert on_the_page(form) == on_the_page(None) == {"open": False}


@pytest.mark.parametrize(
    ("said", "worth", "tick"),
    [
        ('Please tick "Less than 25 000".', "", "Less than 25 000"),
        ("Please tick “More than 25 000”.", "", "More than 25 000"),
        ('Is it "Less than 25 000"?', "", ""),
        ('"Less than 25 000" or "More than 25 000", whichever is right.', "", ""),
        ("Tick the first one.", 'It falls into "Less than 25 000", so', "Less than 25 000"),
    ],
)
def test_a_choice_is_marked_only_once_it_is_clear(said, worth, tick):
    box = Box(label="Income", choices=["Less than 25 000", "More than 25 000"])
    form = FormGuide([box], helping=True, talking_of_it=True, worth=worth)
    assert on_the_page(form, said)["box"]["tick"] == tick


async def test_pages_of_guidance_are_left_out(replies, monkeypatch):
    async def decide(_settings, state, question):
        if "page" in state:
            return {"fill_in": 0.1 if "example" in state["page"] else 0.9}
        return {"form": 0.9}

    monkeypatch.setattr(forms, "decide", decide)
    pages = [
        "Name ____",
        "For example, write the name like this: Surname | R | A | O",
        "Place ____",
    ]
    printed = "[Page 1]\nName ____\n\n[Page 2]\nFor example\n\n[Page 3]\nPlace ____"
    kept, copies = await forms._to_fill_in(Settings(), pages, printed)
    assert kept == [pages[0], pages[2]]
    assert "example" not in copies and "Place" in copies


async def test_a_form_is_read_whole_if_its_pages_cannot_be_sorted(monkeypatch):
    async def decide(*_):
        raise TimeoutError

    monkeypatch.setattr(forms, "decide", decide)
    assert await forms._to_fill_in(Settings(), ["One", "Two"], "") == (["One", "Two"], "")


def test_parts_for_the_office_and_letters_as_numbers():
    piece = "(a) Your name ____ FOR OFFICE USE ONLY Checked by ____"
    box = forms._parsed("a | Your name | - | write | - | - | Your name.", piece)
    assert (box.number, box.label) == ("", "Your name")
    office = forms._parsed("- | Checked by | - | write | - | - | -", piece)
    assert [one.label for one in forms._joined([[box, "FOR OFFICE USE ONLY", office]], {})] == [
        "Your name"
    ]


def test_what_is_printed_beside_a_box_is_kept():
    piece = (
        "6 Father's Name (Only individuals: even married women give their father's name)\nCity (*)"
    )
    box = forms._parsed("6 | Father's Name | - | write | - | - | Your father.", piece)
    assert box.note == "Only individuals: even married women give their father's name"
    assert box.note in about_the_form(FormGuide([box], helping=True, talking_of_it=True))
    assert not forms._parsed("- | City | - | write | - | - | Your city.", piece).note


def test_a_picture_is_left_out_at_the_start_of_a_page():
    assert forms._PICTURE.sub("", "Name\fThis image shows a form\nPlace") == "Name\f\nPlace"
