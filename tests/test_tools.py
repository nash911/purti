import asyncio
import json
import time
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from purti_shared.config import Settings
from purti_shared.db import ResilientStore
from purti_shared.documents import Explanation
from worker import session
from worker.agent import with_reminder
from worker.language import STILL_CHECKING, TIME_IS_UP
from worker.memory import load_context, save_takeaways, visitor_elder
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
from worker.state import Call
from worker.tasks import update_tasks
from worker.tools.registry import MAX_TOOL_USES_PER_TURN, Toolbox

ELDER = "00000000-0000-0000-0000-000000000001"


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
    monkeypatch.setattr("worker.outbound._REDIAL_SECONDS", 0)
    return OutboundCalls(settings)


def say(call, role, text):
    call.transcript.append({"role": role, "text": text})


async def rows(call, table):
    await call.finish_saving()
    return (await call.store.fetch(table)).rows


CALL = {"who": "City Hospital", "goal": "OPD hours?", "speak": "kn-IN", "call_back": False}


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
    errand.running.finish("They do not know.")
    await asyncio.sleep(0.01)
    again = Errand("the Demo Clinic", "Ask again", "en-IN", call_back=True)
    assert "just spoken" in (await outbound.start(call, again))["error"]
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
    tools = Toolbox(errand.line, _outbound_tools(errand.running, outbound, errand.line, None))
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
    tools = Toolbox(errand.line, _outbound_tools(errand.running, outbound, errand.line, None))
    outbound.ask_elder(errand.running, "Visit the branch, or a home visit?")
    await outbound.tell(call, "Neither")
    ending = {"why": "elder_must_decide", "outcome": "They want neither.", "last_words": "Bye"}
    assert (await tools.execute("finish_call", ending))["done"]


async def test_the_elder_is_only_asked_when_needed(call, outbound, errand):
    tools = Toolbox(errand.line, _outbound_tools(errand.running, outbound, errand.line, None))
    question = {"question": "Shall I book it?"}
    known = {"reason": "confirm_what_they_already_asked_for"}
    assert "go ahead" in (await tools.execute("ask_elder", known | question))["error"]
    assert not errand.running.on_hold
    choice = {"reason": "choose_an_option"}
    assert (await tools.execute("ask_elder", choice | question))["status"] == "asking"


async def test_what_purti_says_is_not_logged_twice(call, outbound, errand):
    tools = Toolbox(errand.line, _outbound_tools(errand.running, outbound, errand.line, None))
    assert (await tools.execute("speak", {"words": "Hello"}))["say"] == "Hello"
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
    say(call, "elder", "Something new")
    await save_takeaways(call, settings, "")  # Would fail loudly if it called the model.


async def test_health_is_not_kept_after_a_call(call, settings, monkeypatch):
    async def takeaways(_settings, _messages, model):
        return model(
            topics=[
                {"what": "Has demo pain.", "reveals_health": True, "finished": True},
                {"what": "Asked about a letter.", "reveals_health": False, "finished": False},
            ],
            new_notes=[
                {"kind": "health", "content": "demo pain"},
                {"kind": "fact", "content": "Likes music"},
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


async def test_search_is_only_offered_when_configured(call, settings, outbound, monkeypatch):
    without = elder_toolbox(call, settings, outbound)
    assert "web_search" not in without
    assert "cannot search" in elder_prompt("", without)

    async def post(_self, _url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer key"
        page = {"title": "T", "content": "C" * 5000, "url": "U"}
        request = httpx.Request("POST", "http://search.test")
        return httpx.Response(200, json={"results": [page]}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with_key = settings.model_copy(update={"search_api_key": SecretStr("key")})
    result = await elder_toolbox(call, with_key, outbound).execute("web_search", {"query": "q"})
    assert len(result["results"][0]["text"]) == 900


async def test_each_visitor_has_a_private_copy_of_the_demo_elder(settings):
    store = ResilientStore(None)
    demo = settings.demo_elder_id
    await store.insert("elders", {"id": demo, "full_name": "Demo"})
    await store.insert("memory_notes", {"id": "n1", "elder_id": demo, "content": "seeded"})
    first = await visitor_elder(store, settings, "session-one")
    second = await visitor_elder(store, settings, "session-two")
    assert len({first, second, demo}) == 3
    assert await visitor_elder(store, settings, "session-one") == first
    notes = (await store.fetch("memory_notes", {"elder_id": first})).rows
    assert [note["content"] for note in notes] == ["seeded"]


def test_reading_english_aloud_does_not_change_the_reply_language(call):
    call.heard("kn-IN")
    call.heard("en-IN")
    assert "reply in Kannada" in reminder(call)
    call.indian_language = None
    assert reminder(call).startswith("Reply in English.")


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

    async def notify(text):
        happened.append(text)

    class Worker:
        async def queue_frame(self, frame):
            happened.append(frame.text)

        async def stop_when_done(self):
            happened.append("ended")

    call.notify = notify
    await session._end_on_time(call, SimpleNamespace(worker=Worker()), 0)
    assert "about a minute" in happened[0]
    assert happened[1:] == [TIME_IS_UP[call.language], "ended"]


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
    await toolbox.execute("remember", {"content": "Demo Name", "kind": "name"})
    assert "Name: Demo Name" in await load_context(call)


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
    assert call.without_echo("Is the clinic still open?") == "Is the clinic still open?"
