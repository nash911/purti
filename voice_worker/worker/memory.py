"""What Purti knows before a call starts, and what it keeps afterwards."""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Literal
from unicodedata import category
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from purti_shared.config import Settings
from purti_shared.db import ResilientStore, Row
from purti_shared.documents import LANGUAGE_NAMES
from purti_shared.llm import chat, chat_json
from purti_shared.models import Language

from .checks import can_be_a_name, doubt_about_name
from .clock import clock_time
from .state import Call, was_said

logger = logging.getLogger(__name__)

GREETING_SECONDS = 2.5
_INDIA = ZoneInfo("Asia/Kolkata")


# What is left in a call's row once its caller has been forgotten. The provider's ids are
# removed too, because the number can be looked up with them.
_NOTHING_KEPT = {
    "elder_id": None,
    "session_id": None,
    "caller_number": None,
    "callee_number": None,
    "external_attempt_id": None,
    "external_interaction_id": None,
    "outbound_target_label": None,
    "outbound_display_number": None,
    "transcript": [],
    "summary": None,
    "tasks_completed": [],
}

_WORDS_IN_A_NAME = 5
# The model often writes "Name is Asha", or repeats the elder's whole sentence.
_AROUND_A_NAME = set(
    "my name is the elder elder's their her his called i am nanna hesaru mera naam hai "
    "ನನ್ನ ಹೆಸರು मेरा नाम है".split()
)


def as_name(text: str) -> str:
    """The name itself, or nothing if there is more, or something else, in the text.

    It becomes part of the prompt, how Purti addresses them, and what places are told.
    """
    words = [word for word in text.split() if word.lower().strip(".,:।") not in _AROUND_A_NAME]
    name = " ".join(words).rstrip(" ।")
    if len(name) > 60 or len(words) > _WORDS_IN_A_NAME:
        return ""
    if not all(char in " .'’-\u200c\u200d" or category(char)[0] in "LM" for char in name):
        return ""
    return name if any(char.isalpha() for char in name) else ""


def visitor_id(settings: Settings, session_id: str) -> str:
    """The elder who belongs to a browser."""
    return str(uuid5(NAMESPACE_URL, f"purti:{session_id}:{settings.demo_elder_id}"))


async def visitor_elder(
    store: ResilientStore, settings: Settings, session_id: str, name: str = ""
) -> str:
    """Give each browser its own elder, so visitors never share memories. New ones start empty."""
    elder_id, name = visitor_id(settings, session_id), as_name(name)
    known, fits = await asyncio.gather(
        store.fetch("elders", {"id": elder_id}, limit=1), can_be_a_name(settings, name)
    )
    if not fits:
        # Then Purti asks for it. It may also have been saved before.
        if known.rows and known.rows[0].get("full_name") == name:
            await store.update("elders", {"id": elder_id}, {"full_name": ""})
        name = ""
    if known.rows:
        if name:
            await store.update("elders", {"id": elder_id}, {"full_name": name})
    else:
        await store.insert("elders", {"id": elder_id, "full_name": name})
    return elder_id


async def _unanswered(store: ResilientStore, session_id: str) -> list[Row]:
    """Calls a page asked for that nobody picked up. They have a number, but no elder yet."""
    found = await store.fetch("calls", {"session_id": session_id})
    return [row for row in found.rows if not row.get("elder_id")]


async def linked_elders(store: ResilientStore, elder_id: str, session_id: str) -> set[str]:
    """Who has phoned Purti and typed the code of this page. They are saved by phone number."""
    try:
        # A phone call without a code uses its own id here, and that must not open anything.
        if (await store.fetch("calls", {"id": str(UUID(session_id))}, limit=1)).rows:
            return set()
    except ValueError:
        pass  # Not a call's id.
    calls = (await store.fetch("calls", {"session_id": session_id})).rows
    return {row["elder_id"] for row in calls if row.get("elder_id")} - {elder_id}


async def what_is_remembered(
    store: ResilientStore, elder_id: str, session_id: str
) -> tuple[str, bool]:
    """The elder's name, and whether anything at all is saved about them."""
    elder = {"elder_id": elder_id}
    profile, notes, calls, notices, unanswered = await asyncio.gather(
        store.fetch("elders", {"id": elder_id}, limit=1),
        store.fetch("memory_notes", elder, limit=1),
        store.fetch("calls", elder, order_by="started_at", desc=True, limit=20),
        store.fetch("documents", elder, limit=1),
        _unanswered(store, session_id),
    )
    name = profile.rows[0].get("full_name") or "" if profile.rows else ""
    telling = [column for column in _NOTHING_KEPT if column not in ("elder_id", "session_id")]
    talked = any(row.get(column) for row in calls.rows + unanswered for column in telling)
    return name, bool(name or notes.rows or talked or notices.rows)


async def forget_call(store: ResilientStore, call_id: str) -> None:
    """Keep only when a call was and in which languages, and not whose it was."""
    for table in ("call_events", "tool_calls", "emergency_flags"):
        await store.delete(table, {"call_id": call_id})
    await store.update("calls", {"id": call_id}, dict(_NOTHING_KEPT))


async def forget_elder(store: ResilientStore, elder_id: str, session_id: str) -> None:
    """Delete everything saved about someone."""
    elder = {"elder_id": elder_id}
    unanswered = await _unanswered(store, session_id)
    for row in (await store.fetch("calls", elder)).rows + unanswered:
        await forget_call(store, row["id"])
    for row in unanswered:
        if row.get("status") == "active":  # Without its id, Twilio can no longer update it.
            await store.update("calls", {"id": row["id"]}, {"status": "no_answer"})
    for table in ("memory_notes", "documents", "family_contacts"):
        await store.delete(table, elder)
    await store.update(
        "elders",
        {"id": elder_id},
        {"full_name": "", "phone_e164": None, "city": None, "medications": [], "notes": None},
    )


async def count_forgotten(store: ResilientStore, asked_by: Literal["button", "voice"]) -> None:
    """Note that somebody asked to be forgotten, but not who."""
    now = datetime.now(UTC).isoformat()
    await store.insert("forget_requests", {"asked_by": asked_by, "created_at": now})


_FROM_EARLIER_CALLS = ("Remembered: ", "Call on ", "Notice explained ")


def with_summary(left_to_do: str, text: str) -> str:
    """Working out what is still missing takes a moment of thought, so keep the result."""
    return f"What is left for them to do: {left_to_do}\n{text}"


async def load_context(call: Call) -> str:
    """Describe the elder for the system prompt. Empty if nothing is known."""
    if call.elder_id is None:
        return ""
    store, elder = call.store, {"elder_id": call.elder_id}
    profile, notes, family, calls, notices = await asyncio.gather(
        store.fetch("elders", {"id": call.elder_id}, limit=1),
        store.fetch("memory_notes", elder, order_by="created_at", desc=True, limit=10),
        store.fetch("family_contacts", elder),
        store.fetch("calls", elder, order_by="started_at", desc=True, limit=20),
        store.fetch("documents", elder, order_by="created_at", desc=True, limit=3),
    )
    person = profile.rows[0] if profile.rows else {}
    lines = []
    if name := person.get("full_name"):
        call.name = name
        lines.append(f"Name: {name}")
    if person.get("city"):
        lines.append(f"Lives in: {person['city']}")
    if medicines := person.get("medications"):
        listed = ", ".join(f"{m['name']} ({m.get('schedule') or 'as needed'})" for m in medicines)
        lines.append(f"Medicines: {listed}")
    lines += [f"Family: {member['name']} ({member['relation']})" for member in family.rows]
    lines += [f"Remembered: {note['content']}" for note in notes.rows]
    # Errands can mention health, so they are left for `look_back`, when the elder asks.
    own = [row for row in calls.rows if row.get("channel") != "outbound_third_party"]
    summaries = [row for row in own if row.get("summary")][:3]
    lines += [f"Call on {_when(row['started_at'])}: {row['summary']}" for row in summaries]
    for number, notice in enumerate(notices.rows):
        lines.append(
            f"Notice explained {_when(notice['created_at'])}: {notice['plain_summary']} It asks "
            f"for: {notice['action_required']} By: {notice['deadline_text'] or 'no date given'}"
        )
        if not number and notice.get("raw_text"):
            call.papers.append(with_summary(notice["action_required"], notice["raw_text"]))
    if lines:
        call.record("memory_loaded", "system", payload={"items": len(lines)})
    return "\n".join(lines)


async def write_greeting(settings: Settings, known: str, language: Language) -> str | None:
    """Greet someone Purti has talked with before. None means use a standard greeting."""
    # Asked to mention last time when there was none, the model made something up.
    if not any(line.startswith(_FROM_EARLIER_CALLS) for line in known.splitlines()):
        return None
    prompt = (
        "You are Purti, a warm voice companion for Indian seniors, starting a phone call with "
        "the person described below. You have just greeted them and said who you are, so do not do "
        f"that again. Say what comes next in {LANGUAGE_NAMES[language]}, in its own script, "
        "respectfully and by name if you know it. Write any English word in English letters, or it "
        "is pronounced wrongly. If they were waiting for something or asked "
        "about something last time, mention it in three or four words. End by asking how you can "
        "help. At most 15 words in all. Do not offer anything specific. Never mention health or "
        "medicines: someone else may be listening."
    )
    messages = [{"role": "system", "content": prompt}, {"role": "user", "content": known}]
    fast = settings.model_copy(update={"litellm_model": settings.litellm_structured_model})
    try:
        async with asyncio.timeout(GREETING_SECONDS):
            greeting = (await chat(fast, messages)).strip()
    except Exception as error:
        logger.warning("Using the standard greeting: %s", type(error).__name__)
        return None
    return greeting if 0 < len(greeting) < 250 else None


def _when(started_at: object) -> str:
    """In words, because the model took a call from a minute ago for yesterday's."""
    started = datetime.fromisoformat(str(started_at))
    started = (started if started.tzinfo else started.replace(tzinfo=UTC)).astimezone(_INDIA)
    days = (datetime.now(_INDIA).date() - started.date()).days
    day = {0: "today", 1: "yesterday"}.get(days, f"{days} days ago")
    return f"{started:%A %d %B}, {clock_time(started)} ({day})"


class _Note(BaseModel):
    joke_or_impossible: bool
    kind: Literal["fact", "preference", "question_answer", "task", "relationship", "health"]
    content: str


class _Topic(BaseModel):
    what: str
    reveals_health: bool
    joke_or_impossible: bool
    finished: bool


class _Takeaways(BaseModel):
    elders_own_name: str = ""
    topics: list[_Topic]
    new_notes: list[_Note]


# Asked to leave health out of a summary, the model still mentioned it in half of our tests. It is
# much better at labelling each topic, so the code below does the leaving out.
_TAKEAWAYS_PROMPT = """This is the transcript of a phone call between Purti, a voice assistant, \
and an elderly person. Write notes in English that will help Purti in the next call.

- elders_own_name: the elder's own name, exactly as they said it and without other words. Empty \
if they did not say it.
- topics: each separate thing the elder brought up, with how it ended, in one short sentence \
each. Never combine two things in one topic.
  - reveals_health: true if the sentence says anything about how the elder feels, or about a \
symptom, illness, medicine, treatment or emergency. Only asking when a hospital is open does not.
  - joke_or_impossible: true if the sentence repeats something the elder said as a joke, or that \
cannot be true, such as an impossible age.
  - finished: true only if it was really completed during the call.
- new_notes: lasting facts the elder said about themselves, or things they are waiting for. Use \
kind health for anything about health. Leave out what is already known. \
Often empty. Mark joke_or_impossible as above.

Use only what was said. Never write down ID numbers, passwords or bank details.

Already known:
{known}"""


_OWN_NAME = """An elderly person in India talks to Purti, a voice assistant that has just asked \
for their name. What you read comes from speech recognition.
- elders_own_name: the name they give as their own, in English letters, without titles or other \
words. Empty if they have not said it, or the name is somebody else's, such as a wife or a shop."""


class _OwnName(BaseModel):
    elders_own_name: str


async def keep_out_what_is_no_name(call: Call, settings: Settings, text: str) -> bool:
    """Look at the name in what the elder has just said, before it is part of the conversation.

    Returns whether something was taken out.
    """
    asked = next((li["text"] for li in reversed(call.transcript) if li["role"] == "agent"), "")
    messages = [
        {"role": "system", "content": _OWN_NAME},
        {"role": "user", "content": f"agent: {asked}\nelder: {text}"},
    ]
    try:
        found = await chat_json(settings, messages, _OwnName)
    except Exception as error:
        logger.warning("Could not look for a name: %s", type(error).__name__)
        return False
    name = found.elders_own_name.strip()
    if not name:
        return False
    if await can_be_a_name(settings, name):
        call.gave_no_name = False
        return False
    call.refuse_name(name, text)
    return True


async def learn_name(call: Call, settings: Settings) -> None:
    """The agent often says that it will remember a name, but does not do it, and says it again."""
    said = [line["text"] for line in call.transcript if line["role"] == "elder"]
    conversation = "\n".join(f"{line['role']}: {line['text']}" for line in call.transcript[-6:])
    messages = [
        {"role": "system", "content": _OWN_NAME},
        {"role": "user", "content": conversation},
    ]
    try:
        found = await chat_json(settings, messages, _OwnName)
    except Exception as error:
        logger.warning("Could not look for a name: %s", type(error).__name__)
        return
    name = as_name(found.elders_own_name)
    if not name or not was_said(name, said):
        return
    if doubt := await doubt_about_name(settings, name):
        if doubt != "garbled":
            call.refuse_name(name)
        return
    if call.elder_id and not call.name and not call.forget:
        call.name = name
        await call.store.update("elders", {"id": call.elder_id}, {"full_name": name})


async def save_takeaways(call: Call, settings: Settings, known: str) -> None:
    """After a call, keep a summary and anything worth knowing next time."""
    spoke = any(line["role"] == "elder" for line in call.transcript)
    if call.elder_id is None or call.forget or not spoke:
        return
    conversation = "\n".join(f"{line['role']}: {line['text']}" for line in call.transcript)
    messages = [
        {"role": "system", "content": _TAKEAWAYS_PROMPT.format(known=known or "nothing")},
        {"role": "user", "content": conversation},
    ]
    try:
        takeaways = await chat_json(settings, messages, _Takeaways)
    except Exception as error:
        logger.warning("Could not summarise a call: %s", type(error).__name__)
        return
    if call.forget:  # They asked while the summary was being written.
        return
    # Purti is asked to save the name during the call. This catches the times when it did not.
    name = as_name(takeaways.elders_own_name)
    said = [line["text"] for line in call.transcript if line["role"] == "elder"]
    if (
        name
        and not call.name
        and was_said(name, said)
        and not await doubt_about_name(settings, name)
        and not call.forget
    ):
        await call.store.update("elders", {"id": call.elder_id}, {"full_name": name})
    topics = [
        topic
        for topic in takeaways.topics
        if not (topic.reveals_health or topic.joke_or_impossible)
    ]
    await call.store.update(
        "calls",
        {"id": call.id},
        {
            "summary": " ".join(topic.what for topic in topics) or None,
            "tasks_completed": [topic.what for topic in topics if topic.finished],
        },
    )
    serious = [note for note in takeaways.new_notes if not note.joke_or_impossible]
    for note in serious[:5]:
        # Health details are only ever saved by the `remember` tool, after the elder agrees.
        if note.kind != "health" and not call.forget:
            row = note.model_dump(exclude={"joke_or_impossible"}) | {
                "elder_id": call.elder_id,
                "source_call_id": call.id,
            }
            await call.store.insert("memory_notes", row)
