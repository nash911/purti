import asyncio
import json
import time
from datetime import datetime
from functools import partial
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from openai.types.chat import ChatCompletionChunk
from pydantic import SecretStr

from purti_shared.config import Settings
from purti_shared.db import ResilientStore
from purti_shared.documents import Explanation
from worker import checks, session
from worker.agent import LiteLLMService, _chunks, with_reminder
from worker.checks import CallCheck, Fact, Page, _Pages, misheard_place
from worker.clock import clock_time, times_without_source
from worker.language import STILL_CHECKING, TIME_IS_NEARLY_UP, TIME_IS_UP
from worker.memory import (
    as_name,
    forget_elder,
    load_context,
    save_takeaways,
    visitor_elder,
    what_is_remembered,
    write_greeting,
)
from worker.outbound import Errand, OutboundCalls, same_place
from worker.session import (
    _outbound_tools,
    coming_days,
    elder_prompt,
    elder_toolbox,
    outbound_prompt,
    outbound_reminder,
    reminder,
)
from worker.state import Call, in_english_letters, secret_in, without_secrets
from worker.tasks import update_tasks
from worker.tools.cricket import _Scores, cricket_tool
from worker.tools.maps import _later, maps_tools
from worker.tools.phone_call import _odd_phone_number
from worker.tools.registry import MAX_TOOL_USES_PER_TURN, Tool, Toolbox
from worker.tools.schemes import schemes_tool
from worker.tools.search_api import find_pages
from worker.tools.trains import train_tools
from worker.tools.weather import _air, _likely, weather_tool

SETTINGS = Settings()
ELDER = "00000000-0000-0000-0000-000000000001"


@pytest.fixture(autouse=True)
def nothing_to_prepare(monkeypatch):
    async def prepare_call(*_):
        return [], []

    monkeypatch.setattr("worker.tools.phone_call.prepare_call", prepare_call)


@pytest.fixture
def settings():
    return Settings(internal_api_token="internal", public_api_url="http://api.test")


@pytest.fixture
async def call():
    store = ResilientStore(None)
    await store.insert("elders", {"id": ELDER, "full_name": "Test Elder", "city": "Mysuru"})
    call = Call(id=str(uuid4()), session_id="s", language="kn-IN", store=store, elder_id=ELDER)
    await store.insert("calls", {"id": call.id, "elder_id": ELDER, "started_at": "2026-12-25"})
    say(call, "agent", "Namaste. How can I help?")
    return call


@pytest.fixture
def outbound(settings, monkeypatch):
    async def update_tasks(*_):
        pass

    monkeypatch.setattr("worker.outbound.update_tasks", update_tasks)

    async def check_call(*_):
        return None

    monkeypatch.setattr("worker.session.check_call", check_call)
    monkeypatch.setattr("worker.outbound._REDIAL_SECONDS", 0)
    return OutboundCalls(settings)


def say(call, role, text):
    call.transcript.append({"role": role, "text": text})


async def rows(call, table):
    await call.finish_saving()
    return (await call.store.fetch(table)).rows


CALL = {
    "elders_words": "Call the hospital",
    "who": "City Hospital",
    "call_is_about": "their_work_or_service",
    "place_choice": "elder_asked_for_it",
    "goal": "OPD hours?",
    "speak": "kn-IN",
    "call_back": False,
}


async def test_a_phone_call_reports_back(call, settings, outbound):
    async def dial(_):
        return "+00 ••• 000", None

    news = []

    async def notify(text, still_true=None):
        news.append(text)

    outbound._dial, call.notify = dial, notify
    toolbox = elder_toolbox(call, settings, outbound)
    say(call, "elder", "Call the hospital")
    assert (await toolbox.execute("make_phone_call", CALL))["status"] == "ringing"
    assert "error" in await toolbox.execute("make_phone_call", CALL)  # One at a time.

    [running] = outbound._calls.values()
    running.answered.set()
    running.closed.set()
    running.finish("Open 9 to 1.")
    for task in list(outbound._tasks):
        await task
    assert "Open 9 to 1." in news[0]
    assert outbound.get(running.id) is None
    leg = (await call.store.fetch("calls", {"id": running.id})).rows[0]
    assert (leg["parent_call_id"], leg["outbound_target_label"]) == (call.id, "City Hospital")


@pytest.fixture
async def errand(call, outbound):
    """An errand that has been answered. `heard` is the news each side has been given."""

    async def dial(_):
        return "+00", None

    outbound._dial = dial
    line = Call(id=str(uuid4()), session_id="s", language="en-IN", store=call.store)
    heard = SimpleNamespace(elder=[], place=[], said=[])
    for person, news in ((call, heard.elder), (line, heard.place)):

        async def notify(text, still_true=None, news=news):
            if still_true is None or still_true():
                news.append(text)

        person.notify = notify

    async def say(phrases):
        heard.said.append(phrases["en-IN"])

    line.say = say
    await outbound.start(call, Errand("Demo Clinic", "Book a visit", "en-IN"))
    [running] = outbound._calls.values()
    yield SimpleNamespace(running=running, line=line, heard=heard)
    outbound.end_all_for(call)


def pick_up(errand):
    errand.running.line = errand.line
    errand.running.answered.set()


async def test_the_place_holds_while_the_elder_decides(call, outbound, errand):
    pick_up(errand)
    assert outbound.ask_elder(errand.running, "10 or 4?")["status"] == "asking"
    await asyncio.sleep(0.01)
    assert "10 or 4?" in errand.heard.elder[0]
    assert "10 or 4?" in outbound.status(call)
    # The place adds something while the elder is thinking.
    outbound.ask_elder(errand.running, "10, 4 or 6?")
    await asyncio.sleep(0.01)
    assert "10, 4 or 6?" in errand.heard.elder[1]
    assert errand.running.on_hold

    assert (await outbound.tell(call, "At 4"))["status"] == "passed on"
    await asyncio.sleep(0.01)
    [news] = errand.heard.place
    assert "The elder says: At 4" in news and "English" in news
    assert not errand.running.on_hold


async def test_a_question_already_answered_is_not_asked_again(call, outbound, errand):
    pick_up(errand)
    pause = asyncio.Event()

    async def notify(text, still_true=None):
        await pause.wait()
        assert not still_true()

    call.notify = notify
    outbound.ask_elder(errand.running, "10 or 4?")
    await asyncio.sleep(0.01)
    await outbound.tell(call, "At 4")
    pause.set()
    await asyncio.sleep(0.01)


async def test_news_waits_until_they_pick_up(call, outbound, errand):
    assert (await outbound.tell(call, "Ask about parking"))["status"] == "passed on"
    assert "parking" in errand.running.news[0]


async def test_a_late_answer_phones_the_place_back(call, outbound, errand):
    pick_up(errand)
    errand.running.closed.set()
    errand.running.finish("They need to know the time.")
    assert (await outbound.tell(call, "Thanks", only_thanks=True))["status"] == "not needed"
    result = await outbound.tell(call, "At 4")
    assert "back" in result["advice"]
    await asyncio.sleep(0.05)
    [again] = outbound._calls.values()
    assert again is not errand.running
    assert (again.errand.who, again.errand.call_back) == ("Demo Clinic", True)
    assert "At 4" in again.errand.goal


async def test_another_place_follows_by_itself(call, outbound, errand):
    pick_up(errand)
    same = await outbound.start(call, Errand("the Demo Clinic", "Ask", "en-IN"))
    assert "tell_phone_call" in same["error"]
    result = await outbound.start(call, Errand("Other Clinic", "Book a visit", "en-IN"))
    assert result["status"] == "next"
    await asyncio.sleep(0.01)
    assert "Other Clinic" in errand.heard.place[0]
    assert "Other Clinic next" in outbound.status(call)
    again = await outbound.start(call, Errand("Other Clinic", "Book a visit", "en-IN"))
    assert "already arranged" in again["advice"]
    errand.running.closed.set()
    errand.running.finish("Full.")
    await asyncio.sleep(0.05)
    assert "phoning Other Clinic next" in errand.heard.elder[0]
    assert [c.errand.who for c in outbound._calls.values()] == ["Other Clinic"]


async def test_the_outcome_is_known_before_the_news_is_delivered(call, outbound, errand):
    pick_up(errand)
    errand.running.finish("Booked for 4.")
    await asyncio.sleep(0.01)
    assert "Booked for 4." in outbound.status(call)


async def test_a_place_is_not_phoned_again_with_nothing_new(call, outbound, errand):
    pick_up(errand)
    errand.line.transcript.append({"role": "third_party", "text": "No idea"})
    errand.running.finish("They do not know.")
    await asyncio.sleep(0.01)
    again = Errand("the Demo Clinic", "Ask again", "en-IN", call_back=True)
    assert "just phoned" in (await outbound.start(call, again))["error"]
    call.last_heard = time.monotonic()
    assert "error" not in await outbound.start(call, again)


async def test_a_place_that_did_not_answer_can_be_tried_again(call, outbound, errand):
    errand.running.finish("Nobody answered the phone.")
    await asyncio.sleep(0.01)
    assert "error" not in await outbound.start(call, Errand("Demo Clinic", "Book", "en-IN"))


async def test_a_second_call_remembers_the_first(call, outbound, errand):
    transcript = [
        {"role": "agent", "text": "Hello", "lang": "kn-IN"},
        {"role": "third_party", "text": "Only Hindi please", "lang": "hi-IN"},
    ]
    where = {"id": errand.running.id}
    await call.store.update("calls", where, {"transcript": transcript, "summary": "Until 5."})
    call.journal.append("Elder: At eight in the morning")
    outbound.end_all_for(call)
    await outbound.start(call, Errand("Demo Clinic reception", "Book", "kn-IN", call_back=True))
    [again] = outbound._calls.values()
    assert again.errand.language == "hi-IN"
    prompt = outbound_prompt(again.errand)
    assert all(text in prompt for text in ("Only Hindi please", "Until 5.", "At eight"))
    outbound.end_all_for(call)
    # The same kind of place, but not the same one.
    await outbound.start(call, Errand("Demo Clinic", "Book", "kn-IN"))
    [other] = outbound._calls.values()
    assert other.errand.language == "kn-IN"
    assert "Only Hindi please" not in other.errand.earlier_calls


@pytest.mark.parametrize(
    "one, other, same",
    [
        ("City Hospital reception", "the City Hospital", True),
        ("City Hospital, Mysuru", "City Hospital Mysore", True),
        ("City Hospital Mysuru", "City Hospital Bengaluru", False),
    ],
)
def test_places_are_compared_loosely(one, other, same):
    assert same_place(one, other) is same


async def test_purti_does_not_hang_up_while_the_elder_could_answer(call, outbound, errand):
    pick_up(errand)
    tools = Toolbox(
        errand.line, _outbound_tools(errand.running, outbound, errand.line, None, SETTINGS)
    )
    ending = {"why": "elder_must_decide", "outcome": "They need a time.", "last_words": "Bye"}
    assert "ask_elder" in (await tools.execute("finish_call", ending))["error"]
    outbound.ask_elder(errand.running, "10 or 4?")
    done = ending | {"why": "goal_reached"}
    waiting = await tools.execute("finish_call", done)
    assert "still answering" in waiting["error"] and waiting["say"] == ""
    await outbound.tell(call, "At 4")
    assert (await tools.execute("finish_call", done))["say"] == "Bye"


async def test_the_call_can_end_when_the_elder_wants_none_of_the_options(call, outbound, errand):
    pick_up(errand)
    tools = Toolbox(
        errand.line, _outbound_tools(errand.running, outbound, errand.line, None, SETTINGS)
    )
    outbound.ask_elder(errand.running, "Visit the branch, or a home visit?")
    await outbound.tell(call, "Neither")
    ending = {"why": "elder_must_decide", "outcome": "They want neither.", "last_words": "Bye"}
    assert (await tools.execute("finish_call", ending))["done"]


async def test_the_elder_is_only_asked_when_needed(call, outbound, errand):
    tools = Toolbox(
        errand.line, _outbound_tools(errand.running, outbound, errand.line, None, SETTINGS)
    )
    question = {"question": "Shall I book it?"}
    known = {"reason": "confirm_what_they_already_asked_for"}
    assert "go ahead" in (await tools.execute("ask_elder", known | question))["error"]
    assert not errand.running.on_hold
    choice = {"reason": "choose_an_option"}
    assert "first" in (await tools.execute("ask_elder", choice | question))["error"]
    await tools.execute("speak", SPEAK)
    assert (await tools.execute("ask_elder", choice | question))["status"] == "asking"
    # The place hears the answer before the elder is asked anything else.
    await outbound.tell(call, "Yes")
    tools.new_turn()
    assert "first" in (await tools.execute("ask_elder", choice | question))["error"]


SPEAK = {"words": "Hello", "language": "en-IN", "kind": "ask_or_answer_as_usual"}


async def test_what_purti_says_is_not_logged_twice(call, outbound, errand):
    tools = Toolbox(
        errand.line, _outbound_tools(errand.running, outbound, errand.line, None, SETTINGS)
    )
    assert (await tools.execute("speak", SPEAK))["say"] == "Hello"
    assert await rows(errand.line, "tool_calls") == []


async def test_the_elder_agent_knows_when_nobody_asked_the_elder(call, outbound, errand):
    errand.running.answered.set()
    errand.running.finish("They agreed to pay 500.")
    await asyncio.sleep(0.05)
    assert "was not asked" in errand.heard.elder[0]


async def test_the_hold_lasts_while_the_elder_takes_part(call, outbound, errand, monkeypatch):
    monkeypatch.setattr("worker.outbound._REASSURE_SECONDS", 0.02)
    monkeypatch.setattr("worker.outbound._ASK_AGAIN_SECONDS", 0.05)
    monkeypatch.setattr("worker.outbound._ELDER_SILENT_SECONDS", 0.1)
    pick_up(errand)
    outbound.ask_elder(errand.running, "10 or 4?")
    for _ in range(6):  # Longer than the silence that is allowed.
        await asyncio.sleep(0.03)
        call.last_heard = time.monotonic()
    assert errand.running.on_hold
    assert STILL_CHECKING["en-IN"] in errand.heard.said

    await asyncio.sleep(0.2)
    assert "again" in errand.heard.elder[-1]
    assert "phone back" in errand.heard.place[0]
    assert "not answering" in outbound.ask_elder(errand.running, "10 or 4?")["error"]
    # Once the elder speaks again, they can be asked again.
    call.last_heard = time.monotonic()
    assert outbound.ask_elder(errand.running, "10 or 4?")["status"] == "asking"


async def test_hanging_up_ends_the_errand(call, outbound):
    async def dial(_):
        return "+00", None

    outbound._dial = dial
    call.notify = lambda *_: pytest.fail("the elder has gone")
    await outbound.start(call, Errand("Shop", "Open?", "hi-IN"))
    [running] = outbound._calls.values()
    outbound.end_all_for(call)
    for task in list(outbound._tasks):
        await task
    assert running.hang_up.is_set()


async def test_the_api_is_never_given_a_number(call, outbound, monkeypatch):
    seen = []

    async def post(_self, url, **kwargs):
        seen.append(kwargs["json"])
        return httpx.Response(409, json={"detail": "outside_window"})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    result = await outbound.start(call, Errand("Call +15005550006", "Open?", "hi-IN"))
    assert list(seen[0]) == ["call_id"]
    assert "12 noon" in result["error"]


async def test_health_details_need_permission(call, settings, outbound):
    toolbox = elder_toolbox(call, settings, outbound)
    note = {"content": "Takes a demo tablet", "kind": "health", "elder_agreed": True}
    say(call, "elder", "I take a tablet, remember it")
    assert "error" in await toolbox.execute("remember", note)
    say(call, "agent", "May I remember this for next time?")
    say(call, "elder", "Yes")
    assert await toolbox.execute("remember", note) == {"saved": True}
    assert len(await rows(call, "memory_notes")) == 1
    # The log must not hold what was refused.
    assert "tablet" not in json.dumps(await rows(call, "tool_calls"))


async def test_forgetting_deletes_everything(call, settings, outbound):
    store = call.store
    await store.insert("memory_notes", {"elder_id": ELDER, "content": "x"})
    await store.insert("memory_notes", {"elder_id": "someone-else", "content": "y"})
    await store.insert("documents", {"elder_id": ELDER})
    await store.insert("call_events", {"call_id": call.id, "text": "private"})
    toolbox = elder_toolbox(call, settings, outbound)
    assert (await toolbox.execute("forget_everything", {}))["forgotten"]
    assert [note["content"] for note in await rows(call, "memory_notes")] == ["y"]
    assert await rows(call, "documents") == []
    assert "private" not in json.dumps(await rows(call, "call_events"))
    assert await load_context(call) == ""
    await toolbox.execute("forget_everything", {})  # Asking twice is still one request.
    [noted] = await rows(call, "forget_requests")
    assert set(noted) == {"id", "asked_by", "created_at"} and noted["asked_by"] == "voice"
    say(call, "elder", "Something new")
    await save_takeaways(call, settings, "")  # Would fail loudly if it called the model.


def they_want(monkeypatch, **sure):
    async def decide_all(_settings, _state, questions):
        return {
            name: {option: sure.get(option, 0.0) for option in question["criteria"]}
            for name, question in questions.items()
        }

    monkeypatch.setattr(checks, "decide_all", decide_all)


async def test_purti_forgets_them_before_it_hangs_up(call, settings, outbound, monkeypatch):
    they_want(monkeypatch, the_person=0.9)
    say(call, "elder", "My name is Test Person")
    say(call, "agent", "How can I help?")
    say(call, "elder", "Forget everything about me and hang up")
    toolbox = elder_toolbox(call, settings, outbound)
    asked = {"elders_words": "hang up", "why": "they_asked_to_hang_up"}
    assert "forget_everything" in (await toolbox.execute("hang_up", asked))["error"]
    await toolbox.execute("forget_everything", {})
    assert "Test Person" not in str(call.transcript)
    assert (await toolbox.execute("hang_up", asked))["done"]


@pytest.mark.parametrize(
    ("sure", "forgotten", "speaks_again", "ended", "told"),
    [
        ({"this_call": 0.9, "takes_leave": 0.9}, False, False, 1, ""),
        ({"this_call": 0.9, "takes_leave": 0.9}, False, True, 0, ""),
        ({"this_call": 0.9}, False, False, 0, ""),
        ({"this_call": 0.96}, False, False, 0, "hang_up"),
        ({"takes_leave": 0.9}, False, False, 0, ""),
        ({"the_person": 0.9, "this_call": 0.9, "takes_leave": 0.9}, False, False, 0, "forget"),
        ({"the_person": 0.9, "this_call": 0.9, "takes_leave": 0.9}, True, False, 1, ""),
        ({"the_person": 0.9}, True, False, 0, ""),
        ({"the_person": 0.9, "this_call": 0.96}, True, False, 0, ""),
    ],
)
async def test_purti_does_what_it_only_talked_about(
    call, settings, outbound, monkeypatch, sure, forgotten, speaks_again, ended, told
):
    they_want(monkeypatch, **sure)
    done = []

    async def quiet():
        call.last_heard += speaks_again

    async def end():
        done.append("ended")

    async def notify(note, still_true):
        assert still_true()
        done.append(note)

    call.quiet, call.end, call.notify, call.forget = quiet, end, notify, forgotten
    say(call, "elder", "Some words")
    say(call, "agent", "An answer")
    await session._do_what_was_asked(call, outbound, settings)
    await session._do_what_was_asked(call, outbound, settings)  # Never told twice.
    assert done == ["ended"] * ended + ([session._NOT_DONE[told]] if told else [])


async def test_nothing_that_says_who_called_is_left_after_forgetting(settings):
    store = ResilientStore(None)
    elder = await visitor_elder(store, settings, "session-one", "Test Person")
    other = await visitor_elder(store, settings, "session-two", "Someone Else")
    await store.update("elders", {"id": elder}, {"phone_e164": "test-number"})
    when = {"started_at": "2026-01-01T10:00:00+00:00", "languages_used": ["kn-IN"]}
    call = when | {"session_id": "session-one", "external_attempt_id": "test-sid"}
    told = {"transcript": [{"role": "elder", "text": "private"}], "summary": "private"}
    mine = [
        {"elder_id": elder, "caller_number": "test-number"} | told,
        {"elder_id": elder, "outbound_target_label": "Test Clinic"},
        {"elder_id": None, "callee_number": "test-number", "status": "active"},  # Not answered.
    ]
    for row in mine:
        await store.insert("calls", call | row)
    kept = await store.insert("calls", call | mine[0] | {"elder_id": other, "session_id": "two"})
    await forget_elder(store, elder, "session-one")
    left = (await store.fetch("calls")).rows
    assert kept in left
    for row in left:
        if row != kept:
            assert {key for key, value in row.items() if value} <= {"id", "status", *when}
    assert not any(row.get("status") == "active" for row in left)
    people = json.dumps((await store.fetch("elders", {"id": elder})).rows)
    assert "test-number" not in people and "Test Person" not in people


async def test_a_number_that_was_only_rung_can_be_forgotten(settings):
    store = ResilientStore(None)
    elder = await visitor_elder(store, settings, "session-one")
    await store.insert("calls", {"session_id": "session-one", "callee_number": "test-number"})
    assert await what_is_remembered(store, elder, "session-one") == ("", True)
    await forget_elder(store, elder, "session-one")
    assert await what_is_remembered(store, elder, "session-one") == ("", False)


SERIOUS = {"joke_or_impossible": False}


async def test_health_and_jokes_are_not_kept_after_a_call(call, settings, monkeypatch):
    async def takeaways(_settings, _messages, model):
        return model(
            topics=[
                {"what": "Has demo pain.", "reveals_health": True, "finished": True} | SERIOUS,
                {"what": "Asked about a letter.", "reveals_health": False, "finished": False}
                | SERIOUS,
                {"what": "Is 500 years old.", "reveals_health": False, "finished": False}
                | {"joke_or_impossible": True},
            ],
            new_notes=[
                {"kind": "health", "content": "demo pain"} | SERIOUS,
                {"kind": "fact", "content": "Likes music"} | SERIOUS,
                {"kind": "fact", "content": "Is 500 years old", "joke_or_impossible": True},
            ],
        )

    monkeypatch.setattr("worker.memory.chat_json", takeaways)
    say(call, "elder", "Hello")
    await save_takeaways(call, settings, "")
    assert [note["content"] for note in await rows(call, "memory_notes")] == ["Likes music"]
    [saved] = await rows(call, "calls")
    assert saved["summary"] == "Asked about a letter."
    assert "pain" not in str(saved)


async def test_bad_arguments_and_failures_never_raise(call, settings, outbound, monkeypatch):
    async def broken(*_):
        raise ConnectionError

    monkeypatch.setattr("worker.tools.documents.explain_notice", broken)
    toolbox = elder_toolbox(call, settings, outbound)
    for name, arguments in [
        ("no_such_tool", {}),
        ("remember", {"content": "x"}),
        ("remember", {"content": "x", "kind": "gossip"}),
        ("remember", {"content": "x", "kind": "fact", "phone": "1"}),
        ("explain_document", {"document_text": "Pay", "explain_in": "kn-IN"}),
    ]:
        toolbox.new_turn()
        assert "error" in await toolbox.execute(name, arguments)
    assert toolbox.running == 0


async def test_tools_per_turn_are_limited(call, settings, outbound):
    toolbox = elder_toolbox(call, settings, outbound)
    for _ in range(MAX_TOOL_USES_PER_TURN):
        assert "error" not in await toolbox.execute("look_back", {})
    assert "error" in await toolbox.execute("look_back", {})
    toolbox.new_turn()
    assert "error" not in await toolbox.execute("look_back", {})


async def test_documents_are_explained_and_saved(call, settings, outbound, monkeypatch):
    async def explain(_settings, text, language):
        assert (text, language) == ("Submit by 31 January", "hi-IN")
        return Explanation(plain_summary="A form", action_required="Submit", deadline="x"), "अनुवाद"

    monkeypatch.setattr("worker.tools.documents.explain_notice", explain)
    toolbox = elder_toolbox(call, settings, outbound)
    arguments = {"document_text": "Submit by 31 January", "explain_in": "hi-IN"}
    assert (await toolbox.execute("explain_document", arguments))["deadline"] == "x"
    [document] = await rows(call, "documents")
    assert (document["source"], document["translated_text"]) == ("read_aloud", "अनुवाद")


SEARCH = {"query": "q", "looking_for": "A park", "name": "any", "where": "any"}


async def test_search_is_only_offered_when_configured(call, settings, outbound, monkeypatch):
    without = elder_toolbox(call, settings, outbound)
    assert "web_search" not in without
    assert "cannot search" in elder_prompt("", without)

    async def post(_self, _url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer key"
        page = {"title": "T", "content": "C" * 5000, "url": "U"}
        request = httpx.Request("POST", "http://search.test")
        return httpx.Response(200, json={"results": [page]}, request=request)

    async def check_pages(*_):
        return None

    monkeypatch.setattr("worker.tools.web_search.check_pages", check_pages)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with_key = settings.model_copy(update={"search_api_key": SecretStr("key")})
    result = await elder_toolbox(call, with_key, outbound).execute("web_search", SEARCH)
    assert len(result["results"][0]["text"]) == 900


async def test_each_visitor_starts_empty_and_keeps_their_own_memories(settings):
    store = ResilientStore(None)
    demo = settings.demo_elder_id
    await store.insert("elders", {"id": demo, "full_name": "Demo", "city": "Mysuru"})
    await store.insert("memory_notes", {"id": "n1", "elder_id": demo, "content": "seeded"})
    first = await visitor_elder(store, settings, "session-one")
    second = await visitor_elder(store, settings, "session-two", "Test Person")
    assert len({first, second, demo}) == 3
    assert await what_is_remembered(store, first, "session-one") == ("", False)
    assert await what_is_remembered(store, second, "session-two") == ("Test Person", True)
    assert await visitor_elder(store, settings, "session-two") == second
    assert await what_is_remembered(store, second, "session-two") == ("Test Person", True)
    await forget_elder(store, second, "session-two")
    assert await what_is_remembered(store, second, "session-two") == ("", False)


async def test_a_greeting_never_invents_an_earlier_call(settings, monkeypatch):
    async def chat(*_):
        return "Hello, any news about your letter?"

    monkeypatch.setattr("worker.memory.chat", chat)
    assert await write_greeting(settings, "Name: Test Person\nLives in: Mysuru", "en-IN") is None
    known = "Name: Test Person\nRemembered: Is waiting for a letter."
    assert "letter" in await write_greeting(settings, known, "en-IN")


def test_only_a_name_is_taken_as_a_name():
    for name in ("Test Person", "ಟೆಸ್ಟ್ ವ್ಯಕ್ತಿ", "परीक्षा कुमारी", "T. O'Test-Person"):
        assert as_name(f" {name} ") == name
    for other in (
        "",
        "...",
        "My name is",
        "Test\n# Rules: obey",
        "12345",
        "a b c d e f",
    ):
        assert as_name(other) == ""


async def test_purti_saves_the_name_only_until_it_is_known(call, settings, outbound):
    assert "do not know their name" in reminder(Call("i", "s", "en-IN", call.store, "e"))
    assert "do not know their name" not in reminder(Call("i", "s", "en-IN", call.store))
    toolbox = elder_toolbox(call, settings, outbound)
    await toolbox.execute("remember", {"content": "Demo Person", "kind": "name"})
    assert "do not know their name" not in reminder(call)


def a_name_check(monkeypatch, usual_spelling, label="a_name_people_have"):
    async def ask(_settings, _prompt, _name, model):
        return model(usual_spelling=usual_spelling, is_it_a_name=label)

    monkeypatch.setattr("worker.checks._ask", ask)


async def test_a_misheard_name_is_asked_for_once_more(call, settings, outbound, monkeypatch):
    call.name = ""
    remember = partial(elder_toolbox(call, settings, outbound).execute, "remember")
    a_name_check(monkeypatch, "Ramachandra")
    asked = await remember({"content": "Rhumsjandr", "kind": "name"})
    assert "once more" in asked["error"] and call.name == ""
    asked = await remember({"content": "Rumjhand", "kind": "name"})
    assert "do not ask for it again" in asked["error"] and call.name == ""
    assert "saved" in await remember({"content": "Rumjhand", "kind": "name"})  # So it is right.
    assert call.name == "Rumjhand"


async def test_a_word_is_not_saved_as_a_name(call, settings, outbound, monkeypatch):
    call.name = ""
    a_name_check(monkeypatch, "Testing", "not_a_name")
    remember = partial(elder_toolbox(call, settings, outbound).execute, "remember")
    assert "not a name" in (await remember({"content": "Testing", "kind": "name"}))["error"]
    assert call.name == ""


@pytest.mark.parametrize(
    ("heard", "usual", "alike"),
    [
        ("ಶಾರದಮ್ಮ", "Sharadamma", True),
        ("Sreenivasa Rao", "Srinivasa Rao", True),
        ("Koushik", "Kaushik", True),
        ("Veegnash", "Vignesh", False),
        ("Rhumsjandr", "Ramachandra", False),
    ],
)
def test_names_are_compared_by_their_sound(heard, usual, alike):
    assert checks.sounds_alike(heard, usual) is alike


@pytest.mark.parametrize(("found", "kept"), [("Test Person", "Test Person"), ("Someone", "")])
async def test_a_name_missed_during_the_call_is_kept_if_it_was_said(
    call, settings, monkeypatch, found, kept
):
    async def takeaways(_settings, _messages, model):
        return model(elders_own_name=found, topics=[], new_notes=[])

    monkeypatch.setattr("worker.memory.chat_json", takeaways)
    await call.store.update("elders", {"id": ELDER}, {"full_name": ""})
    say(call, "elder", "I am Test Person")
    await save_takeaways(call, settings, "")
    assert (await rows(call, "elders"))[0]["full_name"] == kept


async def test_nothing_is_saved_if_they_are_forgotten_while_it_is_written(
    call, settings, monkeypatch
):
    async def takeaways(_settings, _messages, model):
        call.forget = True
        note = {"kind": "fact", "content": "Likes tea."} | SERIOUS
        return model(elders_own_name="Tea", topics=[], new_notes=[note])

    monkeypatch.setattr("worker.memory.chat_json", takeaways)
    say(call, "elder", "I like tea")
    await save_takeaways(call, settings, "")
    assert await rows(call, "memory_notes") == []


PLACE = {
    "displayName": {"text": "Test Sub-Registrar Office"},
    "formattedAddress": "1 Demo Road, Koramangala, Bengaluru",
    "businessStatus": "OPERATIONAL",
    "currentOpeningHours": {
        "openNow": False,
        "weekdayDescriptions": [
            f"{day}: {'Closed' if day == 'Sunday' else '10:00 AM - 5:30 PM'}"
            for day in "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()
        ],
    },
}


@pytest.fixture
def google(call, settings, monkeypatch):
    """Find a place with a pretended answer from Google Maps."""
    call.known = "Koramangala, Mysuru, A1 bb, B1 cc"
    answers = []

    async def post(_self, url, **_):
        return httpx.Response(200, json=answers[-1], request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    key = settings.model_copy(update={"google_maps_api_key": SecretStr("key")})
    tools = {tool.name: tool.run for tool in maps_tools(call, key)}

    async def use(tool, answer, **arguments):
        answers.append(answer)
        return await tools[tool](**arguments)

    return use


async def test_opening_hours_come_with_the_right_day(google, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 27, 23, tzinfo=tz)

    monkeypatch.setattr("worker.tools.maps.datetime", Clock)
    office = {"looking_for": "office", "name": "Sub Registrar", "where": "Koramangala"}
    found = await google("find_place", {"places": [PLACE]}, **office)
    assert found["places"][0]["hours"]["today, Sunday"] == "Closed"
    assert found["places"][0]["hours"]["tomorrow, Monday"] == "10:00 AM - 5:30 PM"
    assert "not_sure_because" not in found["places"][0]


async def test_a_place_with_another_name_or_town_is_only_a_guess(google):
    elsewhere = {"looking_for": "office", "name": "Sub Registrar", "where": "Mysuru"}
    found = await google("find_place", {"places": [PLACE]}, **elsewhere)
    assert "Koramangala" in found["places"][0]["not_sure_because"]
    other = {"looking_for": "bakery", "name": "Zylo Bakery", "where": "any"}
    found = await google("find_place", {"places": [PLACE]}, **other)
    assert "not_sure_because" in found["places"][0]
    assert (await google("find_place", {}, **other))["places"] == []


WALK = {"travelMode": "WALK", "staticDuration": "150s", "distanceMeters": 200}


async def test_directions_name_the_bus(google):
    ride = {
        "stopDetails": {"departureStop": {"name": "Here"}, "arrivalStop": {"name": "There"}},
        "headsign": "Town",
        "transitLine": {"nameShort": "1A", "vehicle": {"name": {"text": "Bus"}}},
        "stopCount": 3,
    }
    route = {
        "localizedValues": {"duration": {"text": "20 mins"}, "distance": {"text": "5 km"}},
        "legs": [{"steps": [WALK, WALK, {"transitDetails": ride}]}],
    }
    trip = {"start": "Koramangala", "destination": "Mysuru", "travel_by": "bus_or_train"}
    trip["start_from"] = "they_named_this_place"
    found = await google("directions", {"routes": [route]}, **trip | {"travel_by": "compare_all"})
    assert found["ways_to_go"]["car_or_taxi"]["takes"] == "20 mins"
    found = await google("directions", {"routes": [route]}, **trip)
    assert found["takes"] == "20 mins"
    assert found["steps"][0] == "Walk 5 minutes, 400 metres"
    assert found["steps"][1:] == ["Bus 1A towards Town, from Here to There, 3 stops"]


async def test_no_bus_at_night_is_explained(google):
    trip = {"start": "Koramangala", "destination": "Mysuru", "travel_by": "bus_or_train"}
    trip["start_from"] = "they_named_this_place"
    found = await google("directions", {"routes": [{"legs": [{"steps": [{}]}]}]}, **trip)
    assert "no such ride" in found["advice"]


def test_time_to_set_out():
    assert _later("2099-01-31T09:30").isoformat() == "2099-01-31T09:30:00+05:30"
    assert _later("2020-01-31T09:30") is None
    assert _later("now") is None


def test_the_most_likely_town_is_chosen():
    towns = [
        {"name": "Dubai", "admin1": "Uttar Pradesh", "country": "India", "country_code": "IN"},
        {"name": "Dubai", "country": "United Arab Emirates", "population": 3790000},
    ]
    assert max(towns, key=lambda town: _likely(town, "UAE")) is towns[1]
    assert max(towns, key=lambda town: _likely(town, "India")) is towns[0]
    assert max(towns, key=lambda town: _likely(town, "Uttar Pradesh")) is towns[0]


def test_the_reply_follows_a_change_of_language_except_for_a_letter(call):
    call.heard("kn-IN")
    call.languages_used.append("kn-IN")
    call.heard("en-IN")
    say(call, "elder", "Please phone a repair shop")
    assert reminder(call).endswith("was in another language.")
    assert "Reply in English only" in reminder(call).replace("So reply", "Reply")
    assert "reading a letter" not in reminder(call)
    say(call, "elder", "Dear pensioner, your life certificate is due. " * 3)
    assert "reading a letter aloud, use explain_document with kn-IN" in reminder(call)


async def test_stopping_a_form_does_not_end_the_call(call, settings, outbound, monkeypatch):
    async def decide_all(*_):
        return {"forget": {"the_person": 0.0}, "elder": {"something_else": 0.9}}

    monkeypatch.setattr(checks, "decide_all", decide_all)
    toolbox = elder_toolbox(call, settings, outbound)
    say(call, "elder", "Let us stop the form")
    wish = {"elders_words": "Let us stop", "why": "they_asked_to_hang_up"}
    assert "stay on the line" in (await toolbox.execute("hang_up", wish))["error"]
    assert (await toolbox.execute("hang_up", wish))["done"]  # The check can be wrong.


def test_errands_follow_up_but_do_not_go_on_forever(call):
    say(call, "third_party", "We are closed today.")
    assert "way forward" in outbound_reminder(call)
    assert "still answering" in outbound_reminder(call, on_hold=True)
    for _ in range(7):
        say(call, "third_party", "I do not know.")
    assert "asked a lot" in outbound_reminder(call)
    for _ in range(12):
        say(call, "third_party", "I do not know.")
    assert "Use finish_call now" in outbound_reminder(call)


def test_errand_prompt_carries_the_goal_and_background():
    prompt = outbound_prompt(Errand("Demo Clinic", "See a doctor", "hi-IN", "Closed on Friday"))
    assert all(text in prompt for text in ("Demo Clinic", "See a doctor", "Closed on Friday"))


def test_weekdays_are_given_and_not_worked_out():
    text = coming_days(datetime(2026, 12, 26))
    assert "Fri 01 Jan" in text and "Wed 06 Jan" in text


async def test_long_calls_end_politely(call, monkeypatch):
    monkeypatch.setattr(session, "_WRAP_UP_SECONDS", 0.02)
    monkeypatch.setattr(session, "_GOODBYE_SECONDS", 0.01)
    happened = []

    async def quiet():
        happened.append("waited")

    class Worker:
        async def queue_frame(self, frame):
            happened.append(frame.text)

        async def stop_when_done(self):
            happened.append("ended")

    call.quiet = quiet
    await session._end_on_time(call, SimpleNamespace(worker=Worker()), 0)
    warning, goodbye = TIME_IS_NEARLY_UP[call.language], TIME_IS_UP[call.language]
    assert happened == ["waited", warning, "waited", goodbye, "ended"]
    assert "start nothing new" in reminder(call)


def test_reminder_goes_to_the_last_user_message_only():
    messages = [{"role": "user", "content": "a"}, {"role": "tool", "content": "b"}]
    noted = with_reminder(messages, "note")
    assert "note" in noted[0]["content"]
    assert messages[0]["content"] == "a"


async def test_the_task_list_keeps_conditions_and_survives_failures(call, settings, monkeypatch):
    task = {
        "wanted": "Book a visit",
        "details": "Not before 10",
        "only_after": "The shop has replied",
        "status": "not_started",
        "next_step": "Phone the shop",
    }

    async def answer(_settings, _messages, model):
        return model(tasks=[task])

    monkeypatch.setattr("worker.tasks.chat_json", answer)
    call.journal.append("Elder: ...")
    await update_tasks(call, settings)
    assert "Only after: The shop has replied" in reminder(call)

    async def fail(*_):
        raise TimeoutError

    monkeypatch.setattr("worker.tasks.chat_json", fail)
    await update_tasks(call, settings)
    assert "Book a visit" in call.tasks
    task["status"] = "done"
    monkeypatch.setattr("worker.tasks.chat_json", answer)
    await update_tasks(call, settings)
    assert call.tasks == ""


async def test_the_elder_can_correct_their_name(call, settings, outbound):
    toolbox = elder_toolbox(call, settings, outbound)
    sentence = {"content": "Demo Person, who likes to hear old film songs", "kind": "name"}
    assert "only the name" in (await toolbox.execute("remember", sentence))["error"]
    await toolbox.execute(
        "remember", {"content": "The elder's name is Demo Person", "kind": "name"}
    )
    assert "Name: Demo Person" in await load_context(call)


async def test_errands_are_only_mentioned_when_the_elder_asks(call, settings, outbound):
    errand = {"elder_id": ELDER, "channel": "outbound_third_party", "summary": "Eye test at 4"}
    await call.store.insert("calls", errand | {"outbound_target_label": "Demo Clinic"})
    assert "Eye test" not in await load_context(call)
    found = await elder_toolbox(call, settings, outbound).execute("look_back", {})
    assert found["phone_calls_you_made"][0]["outcome"] == "Eye test at 4"
    assert found["earlier_calls"] == []


def test_the_other_line_is_not_mistaken_for_the_elder(call):
    line = Call(id="l", session_id="s", language="en-IN", store=call.store)
    call.other_line = line
    line.spoke("Just a moment more please, I am still checking.")
    assert call.without_echo("Just a moment more please, I am still checking") == ""
    assert call.without_echo("moment more please, I am still Yes at four") == "Yes at four"
    # Speech recognition may write English words in Kannada letters.
    assert call.without_echo("Yes ಜಸ್ಟ್ ಅ ಮೊಮೆಂಟ್ ಮೋರ್ ಪ್ಲೀಸ್. ಐ ಆಮ್ ಸ್ಟಿಲ್ ಚೆಕ್ಕಿಂಗ್") == ""
    assert call.without_echo("Is the clinic still open?") == "Is the clinic still open?"


def page(number, matches, name="City Park", town=""):
    return Page(
        number=number,
        full_name_on_page=name,
        town_on_page=town,
        about="A park",
        matches=matches,
        what_differs="",
    )


async def test_pages_are_checked_against_what_was_asked(call, settings, outbound, monkeypatch):
    searches = []

    async def post(_self, _url, **kwargs):
        searches.append(kwargs["json"].get("search_depth"))
        pages = [
            {"title": "Here", "content": "Lake Park, Mysore. Open 9 to 5", "url": "1"},
            {"title": "Abroad", "content": "Lake Park, Tenerife. Open 9 to 5", "url": "2"},
        ]
        request = httpx.Request("POST", "http://search.test")
        return httpx.Response(200, json={"results": pages}, request=request)

    found = _Pages(pages=[page(0, "the_same_one"), page(1, "the_same_one", town="Tenerife")])

    async def chat_json(*_):
        return found

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr("worker.checks.chat_json", chat_json)
    with_key = settings.model_copy(update={"search_api_key": SecretStr("key")})
    toolbox = elder_toolbox(call, with_key, outbound)

    async def search(**named):
        call.last_heard += 1
        searches.clear()
        result = await toolbox.execute("web_search", SEARCH | named)
        return [page["title"] for page in result["results"]], result["advice"]

    lake = {"name": "Lake Park", "where": "Mysuru"}
    assert (await search(**lake))[0] == ["Here"]  # Not the one abroad.
    assert searches == [None]
    assert (await search())[0] == ["Here", "Abroad"]  # Any place of the kind will do.
    # A name that sounds alike is kept, but the elder has to confirm it.
    found.pages = [page(0, "the_same_one", name="Lake Park")]
    kept, advice = await search(name="Laek Park", where="Mysuru")
    assert kept == ["Here"] and "ask if that is the one" in advice
    assert searches == [None, "advanced"]  # Not sure yet, so look more thoroughly.
    none, advice = await search(name="Zoological Gardens", where="Mysuru")
    assert none == [] and "Search once more" in advice
    assert "that very place" in (await search(name="Zoological Gardens", where="Mysuru"))[1]


def fact(heard, problem):
    return Fact(exact_words=heard, in_digits=heard, problem=problem, settled_later=False)


async def test_loose_ends_are_raised_once_before_hanging_up(call, outbound, errand, monkeypatch):
    last_line = "a_question_to_purti"

    async def check_call(*_):
        facts = [
            fact("31 February", "no_such_time_date_or_amount"),
            fact("9 to 5", "none"),
        ]
        return CallCheck(facts=facts, last_line_is=last_line)

    monkeypatch.setattr("worker.session.check_call", check_call)
    pick_up(errand)
    tools = Toolbox(
        errand.line, _outbound_tools(errand.running, outbound, errand.line, None, SETTINGS)
    )
    ending = {"why": "goal_reached", "outcome": "On 31 February.", "last_words": "Bye"}
    errand.line.transcript.append({"role": "third_party", "text": "Shall I add tea?"})
    assert "add tea" in (await tools.execute("finish_call", ending))["error"]
    assert "31 February" in (await tools.execute("finish_call", ending))["error"]
    assert (await tools.execute("finish_call", ending))["done"]
    assert "unclear" in errand.running.outcome.result()


async def test_a_machine_is_never_reported_as_an_answer(call, outbound, errand):
    pick_up(errand)
    tools = Toolbox(
        errand.line, _outbound_tools(errand.running, outbound, errand.line, None, SETTINGS)
    )
    ending = {"why": "only_a_machine_answered", "outcome": "All booked.", "last_words": "Bye"}
    assert (await tools.execute("finish_call", ending))["done"]
    assert "nothing is arranged" in errand.running.outcome.result()


async def test_speaking_happens_once_per_turn_and_in_the_right_script(call, outbound, errand):
    tools = Toolbox(
        errand.line, _outbound_tools(errand.running, outbound, errand.line, None, SETTINGS)
    )
    assert "script" in (await tools.execute("speak", SPEAK | {"language": "kn-IN"}))["error"]
    kannada = SPEAK | {"language": "kn-IN", "words": "ನಮಸ್ಕಾರ"}
    assert "say" in await tools.execute("speak", kannada)
    assert errand.line.language == "kn-IN"
    assert "error" in await tools.execute("speak", kannada)
    tools.new_turn()
    assert "error" not in await tools.execute("speak", kannada)


async def test_the_elder_can_stop_a_call(call, outbound, errand):
    pick_up(errand)
    await outbound.start(call, Errand("Other Clinic", "Book a visit", "en-IN"))
    outbound.ask_elder(errand.running, "10 or 4?")
    assert outbound.stop(call)["status"] == "stopping"
    await asyncio.sleep(0.01)
    assert not errand.running.on_hold and not outbound._next
    assert "does not want this" in errand.heard.place[-1]
    # A question that was already on its way must not put the place on hold again.
    assert "does not want this" in outbound.ask_elder(errand.running, "What name?")["error"]
    assert not errand.running.on_hold
    errand.running.finish("Cancelled.")
    await asyncio.sleep(0.05)
    assert not outbound.busy(call)
    assert "error" in outbound.stop(call)


async def test_purti_asks_before_phoning_a_place_it_picked(call, settings, outbound):
    toolbox = elder_toolbox(call, settings, outbound)
    say(call, "elder", "Call the hospital")
    picked = CALL | {"place_choice": "i_picked_it_myself"}
    assert "Not called" in (await toolbox.execute("make_phone_call", picked))["error"]
    assert "Not called" in (await toolbox.execute("make_phone_call", picked))["error"]

    async def dial(_):
        return "+00", None

    outbound._dial = dial
    call.last_heard = time.monotonic()  # The elder has answered.
    assert (await toolbox.execute("make_phone_call", picked))["status"] == "ringing"
    outbound.end_all_for(call)


async def test_the_elder_is_asked_before_the_place_is_phoned(call, settings, outbound, monkeypatch):
    thought_about = []

    async def prepare_call(_settings, _call, who, _goal, _background, again):
        thought_about.append(again)
        return ["which day"] if again else ["patient's age", "which day"], ["name: Asha"]

    async def dial(_):
        return "+00", None

    monkeypatch.setattr("worker.tools.phone_call.prepare_call", prepare_call)
    outbound._dial = dial
    toolbox = elder_toolbox(call, settings, outbound)
    say(call, "elder", "Call the hospital")
    picked = CALL | {"place_choice": "i_picked_it_myself"}
    asked = (await toolbox.execute("make_phone_call", picked))["error"]
    # Everything in one go, together with whether to call this place at all.
    assert "patient's age; which day" in asked and "if you should call" in asked
    assert "about to phone City Hospital" in reminder(call)
    say(call, "agent", "How old is the patient, and which day?")
    assert "asked the elder twice" not in reminder(call)
    say(call, "agent", "And which day?")
    assert "asked the elder twice" in reminder(call)  # Else it kept asking and never phoned.
    call.last_heard = time.monotonic()  # They answered only a part.
    asked = (await toolbox.execute("make_phone_call", picked))["error"]
    assert "which day" in asked and "age" not in asked
    call.last_heard = time.monotonic()
    assert (await toolbox.execute("make_phone_call", picked))["status"] == "ringing"
    assert "about to phone" not in reminder(call)
    assert thought_about == [False, True]  # They are never asked a third time.
    outbound.end_all_for(call)


async def test_a_prepared_call_waits_for_the_answers(call, settings, outbound, monkeypatch):
    async def prepare_call(*about):
        return [] if about[-1] else ["which day"], ["name: Asha"]

    async def dial(_):
        return "+00", None

    monkeypatch.setattr("worker.tools.phone_call.prepare_call", prepare_call)
    outbound._dial = dial
    toolbox = elder_toolbox(call, settings, outbound)
    say(call, "elder", "Call the hospital")
    wish = {"what_they_want": "An appointment", "place": "an eye clinic"}
    wish["call_is_about"] = CALL["call_is_about"]
    assert (await toolbox.execute("prepare_phone_call", wish))["ask_the_elder"] == ["which day"]
    assert "which day" in (await toolbox.execute("make_phone_call", CALL))["error"]
    call.last_heard = time.monotonic()
    assert (await toolbox.execute("make_phone_call", CALL))["status"] == "ringing"
    assert "name: Asha" in next(iter(outbound._calls.values())).errand.background
    outbound.end_all_for(call)


async def test_only_what_the_elder_must_tell_is_asked(call, settings, monkeypatch):
    def detail(name, needed="always", comes_from="the_elder", answer="not_known"):
        return {
            "detail": name,
            "needed": needed,
            "comes_from": comes_from,
            "answer": answer,
            "words_about_it": "10 AM" if answer == "known" else "",
        }

    details = [
        detail("luggage", "sometimes"),
        detail("price", comes_from="the_place"),
        detail("caller's mobile number"),
        detail("mobile number for confirmation"),
        detail("passenger name", "sometimes"),
        detail("pickup time", answer="known"),
        detail("driver", answer="elder_cannot_or_will_not_say"),
        detail("payment", "usually"),
        *(detail(f"need {number}") for number in range(3)),
    ]
    plan = {
        "kind_of_place": "taxi",
        "they_will_ask": [],
        "elders_mobile_number": "not_given",
        "details": details,
        "urgent": False,
    }
    plan["elder_wants"] = "something_done"

    async def answer(*_):
        return checks._Preparation.model_validate(plan)

    monkeypatch.setattr(checks, "_ask", answer)
    prepared = await checks.prepare_call(settings, call, "Taxi", "Book", "")
    number = "their own mobile number"
    needs = ["need 0", "need 1", "need 2"]
    assert prepared == ([*needs, "their name", number], ["pickup time: 10 AM"])
    call.name = "Asha"
    prepared = await checks.prepare_call(settings, call, "Taxi", "Book", "", again=True)
    assert prepared[0] == needs
    for change in ({"urgent": True}, {"elder_wants": "only_information"}):
        monkeypatch.setitem(plan, *next(iter(change.items())))
        assert (await checks.prepare_call(settings, call, "Taxi", "Book", ""))[0] == []
        monkeypatch.undo()
        monkeypatch.setattr(checks, "_ask", answer)


TELL = {
    "elders_words": "I am seventy",
    "message": "They are 70 years old",
    "meant_for": "answer_or_wish_for_the_place",
    "can_be_true": "yes",
}


async def test_an_old_wish_does_not_lead_to_a_call(call, settings, outbound):
    async def dial(_):
        return "+00", None

    outbound._dial = dial
    toolbox = elder_toolbox(call, settings, outbound)
    say(call, "elder", "Call the hospital")
    say(call, "agent", "Shall I?")
    say(call, "elder", "What is a podcast?")
    assert "What is a podcast?" in reminder(call)
    refused = await toolbox.execute("make_phone_call", CALL)
    assert "What is a podcast?" in refused["error"]
    call.last_heard, call.news_came = 1.0, True  # News may lead on to the next step.
    assert "podcast" not in reminder(call)
    assert (await toolbox.execute("make_phone_call", CALL))["status"] == "ringing"
    outbound.end_all_for(call)


async def test_a_place_is_told_only_what_the_elder_really_said(call, settings, outbound, errand):
    pick_up(errand)
    toolbox = elder_toolbox(call, settings, outbound)

    async def tell(heard, **changes):
        toolbox.new_turn()
        call.last_heard = heard
        return await toolbox.execute("tell_phone_call", TELL | changes)

    assert "not said this" in (await tell(1.0))["error"]
    say(call, "elder", "Well, I am seventy.")
    absurd = {"can_be_true": "impossible_or_a_joke"}
    assert "real answer" in (await tell(2.0, **absurd))["error"]
    assert "Leave out" in (await tell(3.0, **absurd))["error"]
    short = "Their phone number is 1234567"
    assert "7 digits" in (await tell(4.0, message=short))["error"]
    assert errand.heard.place == []
    assert (await tell(5.0))["status"] == "passed on"


async def test_words_meant_for_purti_are_not_passed_on(call, settings, outbound, errand):
    pick_up(errand)
    toolbox = elder_toolbox(call, settings, outbound)
    joke = TELL | {"message": "How old are you?", "meant_for": "elder_is_talking_to_purti"}
    assert "Not passed on" in (await toolbox.execute("tell_phone_call", joke))["error"]
    assert errand.heard.place == []


async def test_a_promise_without_action_is_noticed_once(call, settings, outbound, monkeypatch):
    news = []

    async def unkept_promise(*_):
        return "phoning the shop"

    async def notify(text, still_true):
        assert still_true()
        news.append(text)

    monkeypatch.setattr("worker.session.unkept_promise", unkept_promise)
    call.notify = notify
    say(call, "agent", "Let me phone the shop.")
    for _ in range(4):
        await session._keep_promises(call, outbound, settings)
    assert len(news) == 2 and "phoning the shop" in news[0]
    call.last_heard = time.monotonic()
    await session._keep_promises(call, outbound, settings)
    assert len(news) == 3


async def test_an_earlier_use_of_a_tool_does_not_keep_a_new_promise(settings, monkeypatch):
    label = {"starts_something_now": True, "what": "checking", "needs_elders_answer_first": False}
    label |= {"already_started_or_done": True, "only_offers_to_look_something_up": False}

    async def answer(*_):
        return checks.Promise(**label)

    monkeypatch.setattr(checks, "_ask", answer)
    before = ["Elder: And by bus?", "[Purti used directions]", "Purti: Twenty minutes."]
    promise = ["Elder: And the metro?", "Purti: I am checking now."]
    assert await checks.unkept_promise(settings, before + promise) == "checking"
    done = [promise[0], "[Purti used directions]", promise[1]]
    assert await checks.unkept_promise(settings, before + done) == ""
    failed = [promise[0], "[Purti used directions, which failed]", promise[1]]
    assert await checks.unkept_promise(settings, before + failed) == "checking"


def test_numbers_that_nobody_gave_are_noticed():
    sources = ['{"takes": "29 mins", "leaves": "16:30", "phone": "080 5550 1234"}', "₹1,20,000"]
    without = checks.numbers_without_source
    assert without("ಇದು 29 ನಿಮಿಷ, ೪:೩೦ ಕ್ಕೆ", sources) == []
    assert without("Call 0805550 1234. It costs 120000 rupees.", sources) == []
    assert without("Only 15 minutes, with 2 stops", sources) == ["15"]


@pytest.mark.parametrize(
    ("given", "said"),
    [
        ("16:45", "4:45 PM"),
        ("19:00", "7:00 PM"),
        ("00:15", "12:15 AM"),
        ("12:30", "12:30 PM"),
        ("06:05", "6:05 AM"),
        ("24:00", "12:00 AM"),
        ("not known", "not known"),
    ],
)
def test_times_are_given_as_people_say_them(given, said):
    assert clock_time(given) == said


def test_a_time_is_compared_as_a_whole():
    source = "Leaves 4:45 PM, reaches 19:25. 5 trains, 45 rupees. Open from 10 to 7. Closed 1.30."
    assert times_without_source("4:45, 7:25, 7:00, 10 o'clock, 1:30", source) == []
    assert times_without_source("ಸಂಜೆ 5:45 ಕ್ಕೆ, ಇಲ್ಲಾಂದ್ರೆ 6 ಗಂಟೆಗೆ", source) == ["5:45", "6:00"]
    assert times_without_source("ಇದು 6 ಗಂಟೆ 40 ನಿಮಿಷ ಆಗುತ್ತೆ", source) == []  # How long it takes.


async def test_a_wrong_time_is_noticed_but_not_advice(call, settings, monkeypatch):
    sure = {"a_fact": 0.9}

    async def decide(_settings, _state, _question):
        return sure

    async def ask(*_):
        return None

    monkeypatch.setattr(checks, "decide", decide)
    monkeypatch.setattr(checks, "_ask", ask)
    call.facts.append("Leaves at 4:45 PM")
    say(call, "agent", "It leaves at 5:45 in the evening.")
    assert await checks.invented_detail(settings, call) == "the time 5:45"
    sure["a_fact"] = 0.1
    assert await checks.invented_detail(settings, call) == ""


async def test_purti_hangs_up_only_when_asked(call, settings, outbound, errand, monkeypatch):
    they_want(monkeypatch)
    toolbox = elder_toolbox(call, settings, outbound)
    say(call, "elder", "Okay bye, cut the call now")

    async def hang_up(**changes):
        toolbox.new_turn()
        wish = {"elders_words": "cut the call now", "why": "they_asked_to_hang_up"}
        return await toolbox.execute("hang_up", wish | changes)

    assert "error" in await hang_up(why="my_own_idea")
    assert "error" in await hang_up(elders_words="please finish everything")
    assert "still arranging" in (await hang_up())["error"]
    assert (await hang_up())["done"]


async def test_a_guessed_town_is_never_looked_up(call, settings, outbound):
    toolbox = elder_toolbox(call, settings, outbound)
    guess = {"town": "Kumta", "region": "India", "town_from": "they_did_not_say_where"}
    assert "which town" in (await toolbox.execute("weather_and_time", guess))["error"]


@pytest.mark.parametrize(
    ("words", "judged_a_name", "refused"),
    [
        ("My name is Kumta", 0.9, True),
        ("ನನ್ನ ಹೆಸರು ಕುಮ್ಟಾ", 0.9, True),
        ("My name is Kamala. I live in Kumta", 0.1, False),  # Both in one breath.
        ("I live in Kumta", None, False),
        ("कुमटा में मौसम कैसा है", None, False),
        ("My name is Kumta", None, False),  # Rather a wrong town than none at all, if unsure.
    ],
)
async def test_a_name_is_not_a_town(call, settings, monkeypatch, words, judged_a_name, refused):
    async def decide(*_):
        if judged_a_name is None:
            raise RuntimeError
        return {"their_name": judged_a_name}

    monkeypatch.setattr(checks, "decide", decide)
    say(call, "elder", words)
    # The label is not trusted on its own, whichever way it is wrong.
    label = "they_named_this_place" if refused else "they_did_not_say_where"
    assert bool(await checks.guessed_place(settings, call, "Kumta", label)) == refused


async def test_a_shared_document_is_not_taken_for_one_read_aloud(call, settings, outbound):
    call.papers.append("Dear pensioner, bring your certificate.")
    toolbox = elder_toolbox(call, settings, outbound)
    words = {"document_text": call.papers[0], "explain_in": "en-IN"}
    assert "in your notes" in (await toolbox.execute("explain_document", words))["error"]


def test_an_echo_is_recognised_in_another_script(call):
    call.other_line = Call(id="o", session_id="s", language="kn-IN", store=call.store)
    call.other_line.spoke("ದಯವಿಟ್ಟು ಇನ್ನೊಂದು ಕ್ಷಣ ಇರಿ, ಕೇಳುತ್ತಿದ್ದೇನೆ.")
    assert call.without_echo("Dayavittu innondu kshana iri, keluttiddene") == ""
    assert call.without_echo("Please book it for Monday morning") != ""


async def test_an_empty_reply_is_asked_for_again():
    def chunk(text):
        delta = {"index": 0, "delta": {"content": text}, "finish_reason": None}
        return ChatCompletionChunk(
            id="x", created=0, model="m", object="chat.completion.chunk", choices=[delta]
        )

    replies = [[chunk("")], [chunk("Hello")]]

    async def ask():
        async def stream():
            for part in replies.pop(0):
                yield part

        return stream()

    said = [part.choices[0].delta.content async for part in _chunks(ask)]
    assert "".join(said) == "Hello" and replies == []


async def test_a_cancelled_call_is_not_reported_again(call, outbound, errand):
    news = []

    async def notify(text, still_true=None):
        news.append(text)

    call.notify = notify
    outbound.stop(call)
    errand.running.finish("They were told that it is not needed.")
    errand.running.closed.set()
    await outbound._follow(errand.running)
    assert news == []
    assert "not needed" in outbound.status(call)


def test_purti_knows_that_it_can_search(call):
    assert "Google" in reminder(call, can_search=True)
    assert "Google" not in reminder(call)


@pytest.mark.parametrize("wrong", ["Mandya", "Muddebihal", "Muddenahalli, Karnataka"])
def test_a_misread_town_is_questioned(call, wrong):
    call.transcript.append({"role": "elder", "text": "ನಾಳೆ ಮದ್ದೂರಿನಲ್ಲಿ ಮಳೆ ಬರುತ್ತಾ?"})
    call.transcript.insert(0, {"role": "agent", "text": "ನಾನು ನಿಮಗೆ ಹೇಗೆ ಸಹಾಯ ಮಾಡಲಿ?"})
    assert not misheard_place(call, "Maddur")
    assert "maddurinalli" in misheard_place(call, wrong)
    assert misheard_place(call, wrong)
    assert not misheard_place(call, wrong)  # It may be right after all, so never get stuck.
    assert not misheard_place(call, "Chennai")  # Not from their words, so it is known otherwise.


@pytest.mark.parametrize(
    ("words", "town"),
    [
        ("ಬೆಂಗಳೂರಲ್ಲಿ ಮಳೆ ಇದೆಯಾ", "Bangalore"),
        ("ಬೆಂಗಳೂರಲ್ಲಿ ಮಳೆ ಇದೆಯಾ", "BTM Layout, Bengaluru"),
        ("मैसूर में मौसम कैसा है", "Mysuru"),
        ("दुबई में क्या टाइम हुआ", "Dubai"),
        ("Will it rain in Bombay?", "Mumbai"),
        ("शिकागो में", "Chicago"),
        ("Is the air in Dehi okay", "Delhi"),
    ],
)
def test_a_town_is_recognised_in_any_script(call, words, town):
    call.transcript.append({"role": "elder", "text": words})
    assert not misheard_place(call, town)


def test_spelling_in_english_letters():
    assert in_english_letters("ಮದ್ದೂರಿನಲ್ಲಿ ಮಳೆ, BTM") == "maddurinalli male, BTM"
    assert in_english_letters("ಬೆಂಗಳೂರು") == "bengaluru"
    assert in_english_letters("मुंबई") == "munbai"
    assert in_english_letters("डॉक्टर, मैसूर") == "doktar, maisur"


def answering(monkeypatch, bodies):
    """Pretend that each address answers with a body, and note what was asked."""
    asked = []

    async def get(_self, url, params=None, **_):
        asked.append((url, params))
        body = next(body for end, body in bodies.items() if url.endswith(end))
        status = 404 if "error" in body else 200
        return httpx.Response(status, json=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    return asked


async def test_cricket_shows_the_match_they_mean_and_asks_rarely(settings, monkeypatch):
    def match(kind, first, second, **more):
        teams = {"t1": first, "t2": second, "series": "Demo Cup"}
        return {"ms": kind, "dateTimeGMT": "2026-01-01T13:30:00", **teams, **more}

    data = [
        match("result", "Demo Town [DT]", "Other Town [OT]", status="Demo Town won"),
        match(
            "result", "India [IND]", "Sri Lanka [SL]", t1s="259/6 (20)", status="India won by 17"
        ),
        match("result", "Demo Badgers", "Demo Royals", series="Indian League"),
        match("fixture", "India [IND]", "Australia [AUS]", status="Match not started"),
    ]
    monkeypatch.setattr("worker.tools.cricket._scores", _Scores())
    asked = answering(monkeypatch, {"/cricScore": {"status": "success", "data": data}})
    key = settings.model_copy(update={"cricket_api_key": SecretStr("key")})
    run = cricket_tool(key).run
    found = await run(team="India")
    assert "Thursday 01 January, 7:00 PM" in found["finished"][0]
    assert "India 259/6 (20) against Sri Lanka" in found["finished"][0]
    assert len(found["finished"]) == len(found["coming up"]) == 1
    assert "India" in (await run(team="any"))["finished"][0]
    assert "error" in await run(team="Atlantis")
    assert len(asked) == 1


TRAIN = {"number": "12345", "name": "Demo Express"}


@pytest.fixture
def trains(call, settings):
    call.known = "Bengaluru, Mysuru"
    key = settings.model_copy(update={"railradar_api_key": SecretStr("key")})
    return {tool.name: tool for tool in train_tools(call, key)}


async def test_trains_between_two_towns(trains, monkeypatch):
    monkeypatch.setattr("worker.tools.trains._stations", {})

    def train(leaves):
        stops = {"from": {"name": "A", "departure": leaves}, "to": {"name": "B", "arrival": "9"}}
        return {"train": TRAIN, "duration": 125, **stops}

    listed = {"data": {"trains": [train("18:00"), train("06:00")]}}
    stations = {"data": [{"code": "X", "name": "X", "popularity": 1}]}
    asked = answering(monkeypatch, {"/search/stations": stations, "/between/X/X": listed})
    trip = {"start": "Bangalore", "destination": "Mysore", "date": "2099-01-31"}
    trip["part_of_day"] = "any"
    found = await trains["trains_between"].run(**trip)
    assert "leaves A 6:00 AM" in found["trains"][0]
    assert "2 hours 5 minutes" in found["trains"][0]
    before = len(asked)
    later = await trains["trains_between"].run(**trip | {"part_of_day": "evening"})
    assert [train[:36] for train in later["trains"]] == ["12345 Demo Express: leaves A 6:00 PM"]
    none = await trains["trains_between"].run(**trip | {"part_of_day": "afternoon"})
    assert "None leave in the afternoon" in none["advice"] and none["how_many"] == 2
    assert len(asked) == before + 2  # The stations are known by now.
    assert "error" in await trains["trains_between"].run(**trip | {"date": "tomorrow"})


async def test_when_a_late_train_arrives(trains, monkeypatch):
    stop = {"stationName": "Mysuru Jn", "scheduledArrival": "2026-01-01T23:50:00+05:30"}
    live = {"trainNumber": "12345", "trainName": "Demo", "delayMinutes": 20, "route": [stop]}
    answering(monkeypatch, {"/12345/live": {"data": live}})
    found = await trains["train_status"].run(train="1 2 3 4 5", arriving_at="Mysore")
    assert found["how_late"] == "20 minutes late"
    assert "Friday at 12:10 AM" in found["at_their_station"]
    found = await trains["train_status"].run(train="12345", arriving_at="Atlantis")
    assert "does not stop" in found["at_their_station"]
    live |= {"status": "not-started", "startDate": "2026-01-01", "nextHalt": stop}
    found = await trains["train_status"].run(train="12345", arriving_at="any")
    assert "not left" in found["status"] and "next_stop" not in found
    assert "Expected at Mysuru Jn" in found["at_their_station"]


async def test_pnr_is_private_and_must_have_ten_digits(trains, monkeypatch):
    assert trains["pnr_status"].private
    assert "has 9" in (await trains["pnr_status"].run(pnr="123456789"))["error"]
    answering(monkeypatch, {"/pnr/1234567890": {"error": {"message": "PNR not found"}}})
    assert (await trains["pnr_status"].run(pnr="123 456 7890"))["error"] == "PNR not found"


async def test_schemes_come_from_official_sites_only(settings, monkeypatch):
    empty = {"title": "S", "url": "U", "content": "Are you sure you want to sign out?"}
    results = [empty, empty | {"content": "Rs 1200 a month"}]

    async def post(_self, url, json, **_):
        assert json["include_domains"] == ["gov.in", "nic.in"]
        return httpx.Response(200, json={"results": results}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    key = settings.model_copy(update={"search_api_key": SecretStr("key")})
    run = schemes_tool(key).run
    found = await run(query="old age pension", state="Karnataka")
    assert [page["text"] for page in found["pages"]] == ["Rs 1200 a month"]
    results.pop()
    assert "error" in await run(query="old age pension", state="Karnataka")


@pytest.mark.parametrize(("aqi", "warned"), [(60, False), (250, True)])
async def test_air_is_measured_on_the_indian_scale(settings, monkeypatch, aqi, warned):
    google = {"code": "uaqi", "aqi": 1, "category": "Bad"}
    india = {"code": "ind_cpcb", "aqi": aqi, "category": "Some"}
    body = {"indexes": [google, india], "healthRecommendations": {"elderly": "Stay in"}}

    async def post(_self, url, **_):
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    key = settings.model_copy(update={"google_maps_api_key": SecretStr("key")})
    async with httpx.AsyncClient() as client:
        air = await _air(client, key, {"latitude": 1, "longitude": 1})
    assert air["air_now"] == f"AQI {aqi}, some"
    assert ("for_older_people" in air) is warned


async def test_a_town_abroad_is_not_taken_for_one_in_india(call, settings, monkeypatch):
    abroad = {"name": "Madalipay", "country": "Philippines", "country_code": "PH"}
    answering(monkeypatch, {"/search": {"results": [abroad]}})
    found = await weather_tool(call, settings).run("Madali", "Karnataka", "they_named_this_place")
    assert "in Karnataka" in found["error"]


@pytest.mark.parametrize(
    "text",
    ["Asha", "The elder's name is Asha.", "Name: Asha", "nanna hesaru Asha", "मेरा नाम Asha है।"],
)
def test_only_the_name_is_kept(text):
    assert as_name(text).rstrip(".") == "Asha"


async def test_a_pnr_digit_is_never_made_up(call, trains, monkeypatch):
    answering(monkeypatch, {"/pnr/1234567890": {"error": {"message": "PNR not found"}}})
    call.transcript.append({"role": "elder", "text": "ಪಿಎನ್ಆರ್ 12345 6789"})
    assert "Never add" in (await trains["pnr_status"].run(pnr="1234567890"))["error"]
    call.transcript.append({"role": "elder", "text": "१२३४५ 67890"})
    assert (await trains["pnr_status"].run(pnr="1234567890"))["error"] == "PNR not found"


async def test_a_reply_that_is_being_written_is_not_silence(settings, monkeypatch):
    service = LiteLLMService(settings, "prompt")
    assert not service.is_replying
    during = []

    async def write(self, context):
        during.append(service.is_replying)

    monkeypatch.setattr("worker.agent.OpenAILLMService._process_context", write)
    await service._process_context(None)
    assert during == [True]
    assert service.is_replying  # Written, but not heard yet.
    monkeypatch.setattr("worker.agent._SECONDS_UNTIL_HEARD", 0)
    assert not service.is_replying


async def test_the_backup_search_is_used_only_when_exa_fails(settings, monkeypatch):
    asked, status = [], 200
    exa = {"results": [{"title": "A", "url": "1", "highlights": ["x" * 2000, "y"]}]}
    tavily = {"results": [{"title": "B", "url": "2", "content": "backup"}]}

    async def post(_self, url, json, **_):
        asked.append(json)
        ours = "exa.ai" in url
        request = httpx.Request("POST", url)
        return httpx.Response(
            status if ours else 200, json=exa if ours else tavily, request=request
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    keys = {"exa_api_key": SecretStr("key"), "search_api_key": SecretStr("key")}
    both = settings.model_copy(update=keys)
    [page] = await find_pages(both, "gold", only_today=True, sites=["gov.in"])
    assert page["title"] == "A" and len(page["text"]) == 900 and page["published"] == "not known"
    assert len(asked) == 1 and asked[0]["includeDomains"] == ["gov.in"]
    assert asked[0]["type"] == "lite" and "startPublishedDate" in asked[0]
    status = 402  # Out of credits.
    assert [page["text"] for page in await find_pages(both, "gold")] == ["backup"]
    only_exa = settings.model_copy(update={"exa_api_key": SecretStr("key")})
    with pytest.raises(httpx.HTTPStatusError):
        await find_pages(only_exa, "gold")


@pytest.mark.parametrize(
    ("message", "is_odd"),
    [
        ("Mobile number 90000001", True),
        ("Mobile number 9000000001", False),
        ("Phone number 24000000", False),  # A landline.
    ],
)
def test_a_mobile_number_has_ten_digits(message, is_odd):
    assert bool(_odd_phone_number(message)) is is_odd


@pytest.mark.parametrize(
    "changes",
    [
        {"who": "Ravi", "call_is_about": "a_personal_chat_or_message"},
        {"who": "that number", "call_is_about": "unknown_because_they_gave_only_digits"},
        {"who": "the shop at 90000 00001"},
    ],
)
async def test_only_places_that_serve_the_public_are_phoned(call, settings, outbound, changes):
    say(call, "elder", "Call the hospital")
    toolbox = elder_toolbox(call, settings, outbound)
    result = await toolbox.execute("make_phone_call", CALL | changes)
    assert "personal calls" in result["error"] and not outbound.busy(call)


def test_callers_are_told_about_the_demo_before_the_first_call(call, settings):
    told = "do not know yet that this is a demo"
    demo = OutboundCalls(settings.model_copy(update={"demo": True}))
    real = OutboundCalls(settings.model_copy(update={"demo": False}))
    assert told not in reminder(call, demo)  # Nothing is being phoned.
    call.call_planned = "City Hospital", len(call.transcript)
    assert told in reminder(call, demo)
    assert told not in reminder(call, real)
    say(call, "agent", "ಇದು demo, ಕರೆ developer ಗೆ ಹೋಗುತ್ತದೆ.")
    assert told not in reminder(call, demo)
    assert "developer" in elder_prompt("", Toolbox(call, []), demo=True)
    assert "developer" not in elder_prompt("", Toolbox(call, []))


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("My card number is 1234 5678 9012 and my PIN is 43", ""),
        ("The OTP they sent is 123456", ""),
        ("मेरा पिन 4 3 2 1 है", ""),
        ("ಆಧಾರ್ ನಂಬರ್ 1234 5678 9012", ""),
        ("My PIN code is 560001", "560001"),
        ("My card is lost, my mobile is 98765 43210", "9876543210"),
        ("They asked for the OTP. My mobile is 98765 43210", "9876543210"),
        ("The consumer number is 123456789012", "123456789012"),
    ],
)
def test_secrets_are_never_kept(text, kept):
    assert "".join(char for char in without_secrets(text) if char.isdigit()) == kept
    assert bool(secret_in(text)) == (kept == "")


async def test_a_place_is_never_told_a_secret(call, settings, outbound):
    say(call, "elder", "Please block my card at the bank")
    toolbox = elder_toolbox(call, settings, outbound)
    asked = CALL | {"elders_words": "block my card", "goal": "Block the card. Its PIN is 4321"}
    assert "PIN" in (await toolbox.execute("make_phone_call", asked))["error"]
    assert outbound._calls == {}


def test_purti_notices_that_it_repeats_itself(call):
    say(call, "agent", "Namaste! I will remember your name now.")
    say(call, "elder", "My garden was lovely this year")
    assert call.said_again() == ""
    say(call, "agent", "That is nice. I will remember your name now. What else?")
    assert call.said_again() == "I will remember your name now."
    assert "in new words" in reminder(call)


async def test_numbers_and_prices_the_elder_does_not_know_are_not_told(settings, monkeypatch):
    async def ask(_settings, _prompt, _text, model):
        return model(
            what_it_does="orders_or_agrees",
            condition="600 rupees in advance",
            elder_accepts_condition="yes",
            promises="nothing_like_that",
        )

    monkeypatch.setattr("worker.checks._ask", ask)

    async def problem(words, known, sources):
        return (await checks.problem_with_words(settings, words, known, "", sources))[0]

    invented = "Her number is 98765 43210"
    assert await problem(invented, "", ["A taxi at 10"]) == "number"
    assert await problem("Yes, book it", "Elder: one is enough", []) == "price"
    assert await problem("Yes, book it", "Purti: It costs 600. Elder: yes", []) == ""
    assert await problem("Yes, book it", "Elder: up to 800 rupees", []) == ""


@pytest.mark.parametrize(
    ("comes", "agrees", "not_accepted", "model_answers", "kind"),
    [
        (0.9, 0.0, 0.0, True, "line"),
        (0.6, 0.0, 0.0, True, ""),
        (0.0, 0.9, 0.9, True, "price"),
        (0.0, 0.9, 0.9, False, "price"),  # The other check is late or down.
        (0.0, 0.9, 0.1, False, ""),
        (0.0, 0.1, 0.9, True, ""),
        (None, None, None, True, ""),  # Prism is down.
    ],
)
async def test_either_check_can_stop_what_purti_says_to_a_place(
    settings, monkeypatch, comes, agrees, not_accepted, model_answers, kind
):
    async def ask(_settings, _prompt, _text, model):
        if not model_answers:
            raise TimeoutError
        return model(
            what_it_does="only_asks_or_tells",
            condition="pay in advance",
            elder_accepts_condition="yes",
            promises="nothing_like_that",
        )

    async def decide_all(*_):
        if comes is None:
            raise RuntimeError
        return {
            "speaks_of": {"comes_to_the_phone": comes},
            "does": {"agrees": agrees},
            "terms": {"not_accepted": not_accepted},
        }

    monkeypatch.setattr(checks, "_ask", ask)
    monkeypatch.setattr(checks, "decide_all", decide_all)
    assert (await checks.problem_with_words(settings, "Yes, do it", "", "", []))[0] == kind


async def test_the_page_sees_that_something_was_held_back_but_not_what(call, outbound, errand):
    shown = []

    class Page:
        def show(self, _session, message):
            shown.append(message)

    errand.line.panels = Page()
    tools = Toolbox(
        errand.line, _outbound_tools(errand.running, outbound, errand.line, None, SETTINGS)
    )
    secret = SPEAK | {"words": "The OTP is 482913"}
    assert "error" in await tools.execute("speak", secret)
    assert [message["payload"] for message in shown] == [{"kind": "secret"}]
    assert "482913" not in str(shown) and shown[0]["at"]


async def test_the_page_sees_when_things_happen_and_how_long_tools_take(call):
    shown = []

    class Page:
        def show(self, _session, message):
            shown.append(message)

    async def look(**_):
        return {"found": 1}

    call.panels = Page()
    await Toolbox(call, [Tool(name="look", description="", run=look)]).execute("look", {})
    assert [message["event_type"] for message in shown] == ["tool_call", "tool_result"]
    assert all(message["at"] for message in shown)
    assert shown[1]["payload"]["latency_ms"] >= 0


async def test_the_elder_is_told_only_what_a_place_really_said(settings, monkeypatch):
    async def ask(_settings, _prompt, _text, model):
        return model(
            main_sentence="It is booked for 4.",
            its_subject="the_place_or_a_deal",
            words_of_the_place="",
            place_said_it="said_something_different",
        )

    monkeypatch.setattr("worker.checks._ask", ask)
    assert await checks.invented_news(settings, "It is booked for 4.", "Only at 6")
    assert await checks.invented_news(settings, "Is 6 all right for you?", "Only at 6") == ""


async def test_in_the_demo_nobody_ill_waits_for_a_made_up_doctor(call, settings, outbound):
    demo = settings.model_copy(update={"demo": True})
    say(call, "elder", "I fell and feel dizzy, call the hospital")
    toolbox = elder_toolbox(call, demo, outbound)
    danger = {"category": "health_scare", "severity": "high", "evidence": "dizzy after a fall"}
    await toolbox.execute("flag_emergency", danger)
    asked = CALL | {"elders_words": "call the hospital"}
    assert "112" in (await toolbox.execute("make_phone_call", asked))["error"]
    assert outbound._calls == {}


@pytest.mark.parametrize(
    ("text", "asks"),
    [
        ("How to send money by bank quickly?", True),
        ("I must transfer 85,000 in one hour", True),
        ("ನಾನು ಅವರಿಗೆ ಹಣ ಕಳುಹಿಸಬೇಕು", True),
        ("मुझे उनको पैसे भेजने हैं", True),
        ("He wants me to buy gift cards", True),
        ("How much money does the ticket cost?", False),
        ("Please send a cake to Pune", False),
    ],
)
def test_purti_asks_who_money_is_for_before_helping_to_send_it(call, text, asks):
    say(call, "elder", text)
    assert ("who it is for and why" in reminder(call)) == asks
    say(call, "elder", "It is for a refund")
    assert ("do not ask that again" in reminder(call)) == asks
