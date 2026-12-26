import asyncio
import json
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
from worker.outbound import Errand, OutboundCalls
from worker.session import (
    _outbound_tools,
    elder_prompt,
    elder_toolbox,
    outbound_prompt,
    outbound_reminder,
    reminder,
)
from worker.state import Call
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
def outbound(settings):
    return OutboundCalls(settings)


def say(call, role, text):
    call.transcript.append({"role": role, "text": text})


async def rows(call, table):
    await call.finish_saving()
    return (await call.store.fetch(table)).rows


CALL = {"who": "City Hospital", "goal": "OPD hours?", "speak": "kn-IN"}


async def test_a_phone_call_reports_back(call, settings, outbound):
    async def dial(_):
        return "+00 ••• 000", None

    news = []

    async def notify(text):
        news.append(text)

    outbound._dial, call.notify = dial, notify
    toolbox = elder_toolbox(call, settings, outbound)
    say(call, "elder", "Call the hospital")
    assert (await toolbox.execute("make_phone_call", CALL))["status"] == "ringing"
    assert "error" in await toolbox.execute("make_phone_call", CALL)  # One at a time.

    [running] = outbound._calls.values()
    running.answered.set()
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

        async def notify(text, news=news):
            news.append(text)

        person.notify = notify

    async def say(phrases):
        heard.said.append(phrases["en-IN"])

    line.say = say
    await outbound.start(call, Errand("Demo Clinic", "Book a visit", "en-IN"))
    [running] = outbound._calls.values()
    yield SimpleNamespace(running=running, line=line, heard=heard)
    outbound.end_all_for(call)


async def test_the_place_holds_while_the_elder_decides(call, outbound, errand):
    assert "error" in await outbound.tell(call, "Hello")  # Nobody has picked up yet.
    errand.running.line = errand.line
    errand.running.answered.set()
    assert outbound.ask_elder(errand.running, "10 or 4?")["status"] == "asking"
    assert "error" in outbound.ask_elder(errand.running, "10 or 4?")  # One at a time.
    await asyncio.sleep(0.01)
    assert "10 or 4?" in errand.heard.elder[0]
    assert errand.running.on_hold

    assert (await outbound.tell(call, "At 4"))["status"] == "passed on"
    await asyncio.sleep(0.01)
    [news] = errand.heard.place
    assert "The elder says: At 4" in news and "in English" in news
    assert not errand.running.on_hold

    outbound.ask_elder(errand.running, "Which doctor?")
    outbound.ask_elder(errand.running, "Which branch?")
    errand.running.stop_waiting()
    outbound.ask_elder(errand.running, "Which branch?")
    errand.running.stop_waiting()
    assert "enough" in outbound.ask_elder(errand.running, "Anything else?")["error"]

    errand.running.finish("Booked for 4.")
    assert "error" in await outbound.tell(call, "Thanks")


async def test_the_elder_is_only_asked_when_needed(call, outbound, errand):
    tools = Toolbox(errand.line, _outbound_tools(errand.running, outbound, errand.line, None))
    question = {"question": "Shall I book it?"}
    known = {"reason": "confirm_what_they_already_asked_for"}
    assert "go ahead" in (await tools.execute("ask_elder", known | question))["error"]
    assert not errand.running.on_hold
    choice = {"reason": "choose_an_option"}
    assert (await tools.execute("ask_elder", choice | question))["status"] == "asking"


async def test_the_elder_agent_knows_when_nobody_asked_the_elder(call, outbound, errand):
    errand.running.answered.set()
    errand.running.finish("They agreed to pay 500.")
    await asyncio.sleep(0.05)
    assert "was not asked" in errand.heard.elder[0]


async def test_nobody_is_kept_on_hold_forever(call, outbound, errand, monkeypatch):
    monkeypatch.setattr("worker.outbound._REASSURE_SECONDS", 0.01)
    monkeypatch.setattr("worker.outbound._HOLD_SECONDS", 0.04)
    errand.running.line = errand.line
    errand.running.answered.set()
    outbound.ask_elder(errand.running, "10 or 4?")
    await asyncio.sleep(0.2)
    assert errand.heard.said == [STILL_CHECKING["en-IN"]] * 3
    assert "has not answered yet" in errand.heard.place[0]
    assert "not answering" in outbound.ask_elder(errand.running, "10 or 4?")["error"]
    # A late answer still gets through.
    assert (await outbound.tell(call, "At 4"))["status"] == "passed on"


async def test_hanging_up_ends_the_errand(call, outbound):
    async def dial(_):
        return "+00", None

    outbound._dial = dial
    call.notify = lambda _: pytest.fail("the elder has gone")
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
    assert "waiting for the elder" in outbound_reminder(call, on_hold=True)
    for _ in range(7):
        say(call, "third_party", "I do not know.")
    assert "Use finish_call now" in outbound_reminder(call)


def test_errand_prompt_carries_the_goal_and_background():
    prompt = outbound_prompt(Errand("Demo Clinic", "See a doctor", "hi-IN", "Closed on Friday"))
    assert all(text in prompt for text in ("Demo Clinic", "See a doctor", "Closed on Friday"))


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
