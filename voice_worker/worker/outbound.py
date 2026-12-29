"""Phone calls that Purti makes for an elder during their own call.

Both calls run in this process, so the answer goes straight from one to the other.
"""

import asyncio
import logging
import re
import time
from collections.abc import Coroutine
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx

from purti_shared.config import Settings
from purti_shared.db import Row
from purti_shared.documents import LANGUAGE_NAMES
from purti_shared.models import Language

from .checks import CITY_NAMES
from .clock import clock_time
from .language import STILL_CHECKING, SUPPORTED
from .state import Call
from .tasks import update_tasks

logger = logging.getLogger(__name__)

ANSWER_SECONDS = 45  # A little longer than the api lets the phone ring.
_POLL_SECONDS = 2
# While the other person holds. Silence is counted from the elder's last words, so nobody is
# cut off while they are still thinking aloud or asking something.
_REASSURE_SECONDS = 20
_ASK_AGAIN_SECONDS = 45
_ANSWER_ON_ITS_WAY_SECONDS = 8  # Purti needs a moment to pass on what the elder just said.
_ELDER_SILENT_SECONDS = 150
_LONGEST_HOLD_SECONDS = 300
_MAX_QUESTIONS = 8
# Between two calls, so that the first line is really free.
_REDIAL_SECONDS = 2
_TRIES = 2  # In a row, when nobody can be heard.
_LONGEST_GOODBYE_SECONDS = 20
_FACTS_AT_HAND = 8
_INDIA = ZoneInfo("Asia/Kolkata")
_UNREACHABLE = ("busy", "no_answer", "failed", "completed")

_REFUSALS = {
    "outside_window": "Phone calls to other places are closed at this hour. They are possible "
    "from 12 noon to midnight, Indian time.",
    "too_many_calls": "Too many phone calls have been made in the last hour.",
}
_SAYS_DEMO = re.compile("demo|ಡೆಮ|डेम", re.I)


@dataclass(frozen=True)
class Errand:
    who: str
    goal: str
    language: Language
    background: str = ""
    call_back: bool = False  # A place that Purti has phoned before.
    # Filled in when the call is placed.
    elder_conversation: str = ""
    earlier_calls: str = ""
    elder: str = ""  # What the place may need to know about them, such as their name.


def place_is_waiting(who: str, question: str) -> str:
    return (
        f"{who} is holding on the phone and needs an answer: {question}\n"
        "If the elder has already told you the answer, pass it on with tell_phone_call without "
        "asking. Otherwise ask the elder now, in one short sentence with the choices they have."
    )


def call_ended(who: str, outcome: str, elder_has_spoken: bool = True, up_next: str = "") -> str:
    # The agent has mistaken the place's "yes" for the elder's, so say what is certain.
    not_asked = (
        "The elder was not asked anything during that call. If the outcome says that they chose "
        "or agreed to something they never told you, it is a mistake: ask them now.\n"
    )
    then = (
        f"You are phoning {up_next} next, so do not call it yourself. Tell the elder the result "
        "in one sentence."
        if up_next
        else "Now look at everything the elder still wants done. If you know enough for the next "
        "step, do it now without asking. If the place still needs something from the elder, ask "
        "for it: when they answer, use tell_phone_call and it phones them back. Otherwise tell "
        "them the result and what they can do next. Never tell the elder to phone somewhere "
        "themselves, and never guess what the call did not find out."
    )
    return (
        f"Your phone call to {who} has ended. Outcome: {outcome}\n"
        f"{'' if elder_has_spoken else not_asked}{then}"
    )


@dataclass
class OutboundCall:
    id: str
    parent: Call
    errand: Errand
    answered: asyncio.Event = field(default_factory=asyncio.Event)
    hang_up: asyncio.Event = field(default_factory=asyncio.Event)
    closed: asyncio.Event = field(default_factory=asyncio.Event)  # The line is free again.
    outcome: asyncio.Future[str] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )

    line: Call | None = None  # The conversation with the place, once they have answered.
    news: list[str] = field(default_factory=list)  # From the elder, before they answered.
    waiting_for_elder: asyncio.Task | None = None
    question: str = ""  # What the elder is being asked.
    questions_asked: int = 0
    gave_up_at: float | None = None  # When the elder went quiet, until they speak again.
    second_looks: set[str] = field(default_factory=set)  # Doubts already raised before hanging up.
    unwanted: bool = False  # The elder has changed their mind about this call.
    # The place does not know yet what the elder wants, or what they have just answered.
    place_must_hear: bool = True
    elder_has_spoken: bool = False  # Whether anything from the elder reached this call.

    @property
    def on_hold(self) -> bool:
        return self.waiting_for_elder is not None and not self.waiting_for_elder.done()

    @property
    def elder_is_silent(self) -> bool:
        return self.gave_up_at is not None and self.parent.last_heard <= self.gave_up_at

    @property
    def can_ask_elder(self) -> bool:
        reachable = self.parent.notify is not None and not self.elder_is_silent
        return reachable and not self.unwanted and self.questions_asked < _MAX_QUESTIONS

    def prepare_line(self) -> Call:
        """The conversation with the place, once they have picked up."""
        parent = self.parent
        self.line = Call(
            id=self.id,
            session_id=parent.session_id,
            language=self.errand.language,
            store=parent.store,
            elder_id=parent.elder_id,
            other_line=parent,
            panels=parent.panels,
        )
        return self.line

    def stop_waiting(self) -> None:
        if self.waiting_for_elder:
            self.waiting_for_elder.cancel()
            self.waiting_for_elder = None

    def finish(self, outcome: str) -> None:
        self.stop_waiting()
        if not self.outcome.done():
            self.outcome.set_result(outcome)


@dataclass(frozen=True)
class _Phoned:
    who: str
    until: float
    times: int
    somebody_spoke: bool


class OutboundCalls:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._calls: dict[str, OutboundCall] = {}
        # For each elder's call: the place to phone next, and the last one phoned.
        self._next: dict[str, Errand] = {}
        self._last: dict[str, Errand] = {}
        self._results: dict[str, str] = {}
        # The last place phoned: when, how often in a row, and whether anyone spoke there.
        self._phoned: dict[str, _Phoned] = {}
        self._tasks: set[asyncio.Task] = set()

    def get(self, call_id: str) -> OutboundCall | None:
        return self._calls.get(call_id)

    async def start(self, parent: Call, errand: Errand, *, elder_answered: bool = False) -> dict:
        """Phone a place, now or as soon as the line is free.

        The outcome reaches the elder's call later, through `parent.notify`.
        """
        if parent.ending:
            return {"error": "This call is about to end, so it is too late to phone anyone."}
        last = self._phoned.get(parent.id)
        if (
            last
            and not elder_answered
            and same_place(last.who, errand.who)
            and parent.last_heard <= last.until
            and (last.somebody_spoke or last.times >= _TRIES)
        ):
            # Asking the same people again, with nothing new to say, only annoys them.
            return {
                "error": f"You have just phoned {last.who}, and the elder has said nothing since. "
                "Do not phone them again. Tell the elder what you found out and what is still "
                "unknown, and let them decide."
            }
        current = self._current(parent)
        if current is None:
            return await self._begin(parent, errand)
        here = current.errand.who
        if not current.outcome.done() and not current.unwanted:
            if same_place(here, errand.who):
                return {
                    "error": f"You are on the phone with {here} right now. To tell or ask them "
                    "something, use tell_phone_call. To phone a different place of the same "
                    'kind, give it a name that shows this, such as "another shop nearby".'
                }
            self._send(
                current,
                f"After this call you will phone {errand.who}, because the elder wants this: "
                f"{errand.goal}. If that means they no longer need {here}, thank them and use "
                "finish_call. Otherwise finish what you are doing here first.",
            )
        waiting = self._next.get(parent.id)
        if waiting and same_place(waiting.who, errand.who):
            return {
                "status": "next",
                "advice": f"This was already arranged. You will phone {waiting.who} next by "
                "itself, so there is nothing more to do now.",
            }
        self._next[parent.id] = errand
        return {
            "status": "next",
            "advice": f"Tell the elder in {LANGUAGE_NAMES[parent.language]}, in one short "
            f"sentence, that you are finishing with {here} and will phone {errand.who} right "
            "after. It happens by itself. The line is not busy, so do not say that it is.",
        }

    async def tell(self, parent: Call, message: str, only_thanks: bool = False) -> dict:
        """Pass on something from the elder, phoning the place back if the call has ended."""
        current = self._current(parent)
        if current and current.unwanted:
            return {
                "error": f"You are ending the call to {current.errand.who}. If the elder "
                "wants something there after all, use make_phone_call."
            }
        if current and not current.outcome.done():
            return self._pass_on(current, message)
        last = self._last.get(parent.id)
        if last is None:
            return {"error": "You have not phoned anyone yet. Use make_phone_call."}
        if only_thanks:
            return {"status": "not needed", "advice": "That call has ended with thanks already."}
        goal = f"{message} (Earlier goal: {last.goal})"
        result = await self.start(
            parent, replace(last, goal=goal, call_back=True), elder_answered=True
        )
        if "error" not in result:
            result["advice"] = (
                f"Tell the elder in {LANGUAGE_NAMES[parent.language]}, in one short sentence, "
                f"that you are phoning {last.who} back to tell them. Nothing is settled yet."
            )
        return result

    def stop(self, parent: Call) -> dict:
        """The elder has changed their mind. End politely, since somebody may be on the line."""
        queued = self._next.pop(parent.id, None)
        current = self._current(parent)
        if current is None or current.outcome.done():
            if queued:
                return {"status": "stopped", "advice": f"You will not phone {queued.who}."}
            return {
                "error": "No phone call is going on. To cancel something that was booked, use "
                "tell_phone_call, which phones them back."
            }
        if current.unwanted:
            return {"status": "stopping", "advice": "You are already ending that call."}
        current.stop_waiting()
        current.unwanted = current.elder_has_spoken = True
        self._send(
            current,
            "The elder does not want this any more. Agree to nothing and ask nothing. Say sorry "
            "for the trouble in a few words with finish_call, as elder_changed_their_mind.",
        )
        return {
            "status": "stopping",
            "advice": f"You are ending the call to {current.errand.who}. Say so in a few words, "
            "and go on with what the elder wants instead, if anything.",
        }

    def wrap_up(self, parent: Call) -> None:
        """The elder's own call must end soon, so let the place go politely."""
        self._next.pop(parent.id, None)
        current = self._current(parent)
        if current and not current.outcome.done() and not current.unwanted:
            current.stop_waiting()
            self._send(
                current,
                "The elder's line closes in a minute. Ask nothing more. Thank this person and "
                "use finish_call now, with what you know so far.",
            )

    def demo_to_tell(self, parent: Call) -> str:
        """Nobody should wait for a taxi that was never booked, so this is due until it is said."""
        if not self._settings.demo or not (parent.is_planning_a_call or self.busy(parent)):
            return ""
        said = (line["text"] for line in parent.transcript if line["role"] == "agent")
        if any(_SAYS_DEMO.search(text) for text in said):
            return ""
        return (
            " They do not know yet that this is a demo. In your next words to them, add one short "
            "sentence that says: in this demo version, calls go to the developer, who plays the "
            'person there. Use the English words "demo" and "developer". This sentence may come '
            "on top of the others."
        )

    def not_settled(self, parent: Call) -> str:
        """The agent has mistaken what the elder wants for what the place agreed to."""
        current = self._current(parent)
        if current is None or current.outcome.done() or current.unwanted:
            return ""
        return (
            f" {current.errand.who} has not agreed to anything yet. What the elder wants is only a "
            "wish until an [Update] says how the call ended, so never say that something is "
            "booked, fixed or agreed."
        )

    def heard_from_places(self, parent: Call) -> str | None:
        """What Purti knows from the places it phoned or looked up. None if it phoned nobody."""
        current = self._current(parent)
        if current is None and parent.id not in self._last:
            return None
        line = current.line.transcript if current and current.line else []
        said = [entry["text"] for entry in line if entry["role"] == "third_party"]
        result = self._results.get(parent.id, "")
        looked_up = parent.facts[-_FACTS_AT_HAND:]
        return "\n".join(
            ["Looked up, and true as well:", *looked_up, "On the phone:", result, *said]
        )

    def busy(self, parent: Call) -> bool:
        """Whether a phone call for this elder is going on or about to start."""
        current = self._current(parent)
        return parent.id in self._next or (current is not None and not current.outcome.done())

    def status(self, parent: Call) -> str:
        """What the elder's agent must keep in mind about a phone call that is going on."""
        current, waiting = self._current(parent), self._next.get(parent.id)
        then = f" You will phone {waiting.who} next, by itself." if waiting else ""
        if current is None or current.outcome.done():
            # The elder may speak before the news of the outcome has reached the agent.
            return f"{self._results.get(parent.id, '')}{then}".strip()
        who = current.errand.who
        if current.unwanted:
            return f"You are ending the call to {who}, because the elder does not want it.{then}"
        if current.on_hold:
            return (
                f"{who} is holding on the phone, waiting for the elder to answer this: "
                f"{current.question} If the elder's words answer any part of it, or are a "
                f"question or wish for {who}, use tell_phone_call now, before you search or "
                "reply. If they want a different place instead, use make_phone_call for it. If "
                "they do not want this any more, use stop_phone_call. If they only asked you "
                f"something, answer it and ask them again.{then}"
            )
        return (
            f"You are on the phone with {who} for the elder and will get an [Update]. They know "
            "the goal you gave. Only if the elder has just said something new that they should "
            "know, use tell_phone_call. If they do not want this call or this place, use "
            f"stop_phone_call first, before anything else.{then}"
        )

    def ask_elder(self, outbound: OutboundCall, question: str) -> dict:
        """Put a question to the elder while the place holds. The answer comes through `tell`."""
        if outbound.unwanted:
            return {"error": "The elder does not want this any more. Use finish_call now."}
        if outbound.elder_is_silent:
            return {
                "error": "The elder is not answering, so do not hold again. Say that you will "
                "phone back when they have decided, and use finish_call."
            }
        if not outbound.can_ask_elder:
            return {"error": "The elder cannot be asked again. Go on with what you know."}
        outbound.questions_asked += 1
        outbound.question = question
        if outbound.on_hold:  # The place has added something while the elder was thinking.
            self._ask(outbound, place_is_waiting(outbound.errand.who, question))
        else:
            outbound.waiting_for_elder = asyncio.create_task(self._hold(outbound))
        return {"status": "asking", "advice": "Their answer will reach you as an [Update]."}

    def end_all_for(self, parent: Call) -> None:
        """The elder has gone, so there is nobody to bring an answer to."""
        self._next.pop(parent.id, None)
        self._last.pop(parent.id, None)
        self._results.pop(parent.id, None)
        self._phoned.pop(parent.id, None)
        for call in list(self._calls.values()):
            if call.parent is parent:
                call.hang_up.set()
                call.finish("")
                del self._calls[call.id]

    def _current(self, parent: Call) -> OutboundCall | None:
        return next((c for c in self._calls.values() if c.parent is parent), None)

    def _pass_on(self, outbound: OutboundCall, message: str) -> dict:
        outbound.stop_waiting()
        outbound.elder_has_spoken = outbound.place_must_hear = True
        outbound.gave_up_at = None
        self._send(
            outbound,
            f"The elder says: {message}\nNow use speak to tell {outbound.errand.who} what they "
            "need from this, and carry on.",
        )
        return {
            "status": "passed on",
            "advice": f"Tell the elder in {LANGUAGE_NAMES[outbound.parent.language]}, in a few "
            "words, that you are telling them now. If they also asked you for something else, do "
            "that too. Nothing is booked or settled until the [Update] says so, so do not say "
            "that it is.",
        }

    def _send(self, outbound: OutboundCall, news: str) -> None:
        if outbound.line is None or outbound.line.notify is None:
            outbound.news.append(news)
            return
        language = LANGUAGE_NAMES[outbound.line.language]
        self._run(outbound.line.notify(f"{news} Speak {language}."))

    async def _begin(self, parent: Call, errand: Errand) -> dict:
        outbound = OutboundCall(id=str(uuid4()), parent=parent, errand=errand)
        self._calls[outbound.id] = outbound
        try:
            earlier, language = await _earlier_calls(parent, errand)
            elder = await _about_the_elder(parent)
            outbound.errand = self._last[parent.id] = replace(
                errand,
                language=language or errand.language,
                earlier_calls=earlier,
                elder=elder,
                elder_conversation="\n".join(parent.journal[-40:]),
            )
            await parent.store.insert(
                "calls",
                {
                    "id": outbound.id,
                    "session_id": None if parent.forget else parent.session_id,
                    "elder_id": None if parent.forget else parent.elder_id,
                    "channel": "outbound_third_party",
                    "direction": "outbound",
                    "parent_call_id": parent.id,
                    "outbound_target_label": None if parent.forget else errand.who,
                    "started_at": datetime.now(UTC).isoformat(),
                },
            )
            number, refusal = await self._dial(outbound.id)
        except BaseException:
            self._calls.pop(outbound.id, None)
            raise
        if refusal:
            self._calls.pop(outbound.id, None)
            await parent.store.update("calls", {"id": outbound.id}, {"status": "failed"})
            return {
                "error": refusal,
                "advice": "Say you could not reach them, share anything useful you know, and "
                "suggest what the elder can do. Do not promise to call later.",
            }
        parent.record(
            "outbound_dialing", "agent", errand.who, payload={"number": number, "to": errand.who}
        )
        self._run(self._follow(outbound))
        return {
            "status": "ringing",
            "advice": f"Tell the elder in {LANGUAGE_NAMES[parent.language]}, in one short "
            "sentence, that you are calling now. You do not have the answer yet.",
        }

    def _run(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _ask(self, outbound: OutboundCall, news: str) -> None:
        """Finding a pause in the elder's call takes a while. They may answer before that."""
        question = outbound.question
        waiting = outbound.waiting_for_elder

        def still_open() -> bool:
            same = outbound.waiting_for_elder is waiting or waiting is None
            return same and outbound.on_hold and outbound.question == question

        self._run(outbound.parent.notify(news, still_open))

    async def _hold(self, outbound: OutboundCall) -> None:
        """Keep the place on the line for as long as the elder is still taking part."""
        parent, who = outbound.parent, outbound.errand.who
        self._ask(outbound, place_is_waiting(who, outbound.question))
        clock = asyncio.get_running_loop().time
        started = reassured = clock()
        asked_again = False
        while True:
            await asyncio.sleep(min(1, _REASSURE_SECONDS))
            now = clock()
            quiet = now - max(started, parent.last_heard)
            if quiet >= _ELDER_SILENT_SECONDS or now - started >= _LONGEST_HOLD_SECONDS:
                break
            if quiet < _ASK_AGAIN_SECONDS:
                asked_again = False
            elif not asked_again and parent.notify:
                asked_again = True
                news = f"{who} is still holding: {outbound.question}\nGently ask the elder again."
                self._ask(outbound, news)
            waited = now - reassured
            on_its_way = parent.last_heard > started and quiet < _ANSWER_ON_ITS_WAY_SECONDS
            if waited < _REASSURE_SECONDS * (2 if on_its_way else 1):
                continue
            if outbound.line and outbound.line.say:
                reassured = now
                await outbound.line.say(STILL_CHECKING)
        outbound.gave_up_at = clock()
        self._send(
            outbound,
            "The elder has not decided yet, so do not keep the person waiting. Say that you will "
            "phone back once they have. Ask until when that is possible if it matters, then use "
            "finish_call.",
        )

    async def _dial(self, call_id: str) -> tuple[str | None, str | None]:
        """Ask the api to place the call. Returns the masked number, or why it was refused."""
        token = self._settings.internal_api_token
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                f"{self._settings.public_api_url.rstrip('/')}/internal/outbound-call",
                json={"call_id": call_id},
                headers={"X-Internal-Token": token.get_secret_value() if token else ""},
            )
        if response.is_success:
            return response.json()["number"], None
        try:
            reason = response.json()["detail"]
        except (ValueError, KeyError, TypeError):
            reason = "unknown"
        logger.warning("Outbound call refused: %s %s", response.status_code, reason)
        return None, _REFUSALS.get(str(reason), "Phone calls are not working right now.")

    async def _follow(self, outbound: OutboundCall) -> None:
        parent, who = outbound.parent, outbound.errand.who
        if not await self._is_answered(outbound):
            outbound.finish("Nobody answered the phone.")
            outbound.closed.set()
        outcome = await outbound.outcome
        if outbound.hang_up.is_set():
            return
        before = self._phoned.get(parent.id)
        again = before and same_place(before.who, who) and parent.last_heard <= before.until
        spoke = outbound.line is not None and outbound.line.someone_spoke
        times = before.times + 1 if again else 1
        self._phoned[parent.id] = _Phoned(who, time.monotonic(), times, spoke)
        parent.record("outbound_result", "agent", outcome, payload={"to": who})
        clock = clock_time(datetime.now(_INDIA))
        self._results[parent.id] = f"Your last phone call, to {who}, ended at {clock}: {outcome}"
        parent.journal.append(f"[Phone call to {who} ended. {outcome}]")
        if not parent.forget:
            await parent.store.update("calls", {"id": outbound.id}, {"summary": outcome})
        up_next = self._next.get(parent.id)
        await update_tasks(parent, self._settings)
        # After a change of mind the elder has moved on, and `status` still shows how it ended.
        if parent.notify and not outbound.unwanted:
            next_place = up_next.who if up_next else ""
            news = call_ended(who, outcome, outbound.elder_has_spoken, next_place)
            self._run(parent.notify(news))
        try:
            async with asyncio.timeout(_LONGEST_GOODBYE_SECONDS):
                await outbound.closed.wait()
        except TimeoutError:
            logger.warning("Call %s took too long to close", outbound.id)
        await asyncio.sleep(_REDIAL_SECONDS)
        if self._calls.pop(outbound.id, None) is None:
            return  # The elder has left.
        if errand := self._next.pop(parent.id, None):
            result = await self._begin(parent, errand)
            if "error" in result and parent.notify:
                await parent.notify(
                    f"You could not phone {errand.who}. {result['error']} Tell the elder."
                )

    async def _is_answered(self, outbound: OutboundCall) -> bool:
        deadline = asyncio.get_running_loop().time() + ANSWER_SECONDS
        while asyncio.get_running_loop().time() < deadline and not outbound.outcome.done():
            try:
                async with asyncio.timeout(_POLL_SECONDS):
                    await outbound.answered.wait()
                return True
            except TimeoutError:
                pass
            # Twilio tells the api when nobody answers, and the api saves it here.
            found = await outbound.parent.store.fetch("calls", {"id": outbound.id}, limit=1)
            status = found.rows[0].get("status") if found.rows else None
            if status in _UNREACHABLE and not outbound.answered.is_set():
                return False
        return outbound.answered.is_set() or outbound.outcome.done()


# Words that do not help to tell two places apart.
_COMMON_WORDS = {"the", "a", "of", "in", "at", "reception", "desk", "office", "company", "local"}


def same_place(one: str, other: str) -> bool:
    """The agent words a name a little differently each time, so compare loosely."""
    first, second = _name_words(one), _name_words(other)
    if not first or not second:
        return one.strip().lower() == other.strip().lower()
    return len(first & second) / len(first | second) >= 0.6


def _name_words(name: str) -> set[str]:
    words = re.findall(r"\w+", name.lower())
    return {CITY_NAMES.get(word, word) for word in words} - _COMMON_WORDS


def _conversation(transcript: list[dict], *, them: str, last: int) -> str:
    lines = [
        f"{'Purti' if line['role'] == 'agent' else them}: {line['text']}" for line in transcript
    ]
    return "\n".join(lines[-last:])


async def _about_the_elder(parent: Call) -> str:
    """Only what any place may ask a customer. Health and family are left out."""
    if parent.elder_id is None:
        return "A senior citizen"
    found = await parent.store.fetch("elders", {"id": parent.elder_id}, limit=1)
    person = found.rows[0] if found.rows else {}
    known = {
        "Age group": "senior citizen",
        "Name": person.get("full_name"),
        "Lives in": person.get("city"),
    }
    return ". ".join(f"{label}: {value}" for label, value in known.items() if value)


async def _earlier_calls(parent: Call, errand: Errand) -> tuple[str, Language | None]:
    """What Purti learned on earlier errands, and the language this place prefers."""
    owner = {"elder_id": parent.elder_id} if parent.elder_id else {"parent_call_id": parent.id}
    found = await parent.store.fetch(
        "calls",
        {**owner, "channel": "outbound_third_party"},
        order_by="started_at",
        desc=True,
        limit=10,
    )
    language: Language | None = None
    same: list[str] = []
    others: list[str] = []
    for row in found.rows:
        name, outcome = str(row.get("outbound_target_label")), row.get("summary")
        when = _spoken_time(row)
        if not (errand.call_back and same_place(name, errand.who)):
            if outcome and len(others) < 3:
                others.append(f"- {name}, {when}: {outcome}")
            continue
        transcript = row.get("transcript") or []
        theirs = [line.get("lang") for line in transcript if line["role"] == "third_party"]
        if not theirs or len(same) == 2:
            continue
        if language is None and theirs[-1] in SUPPORTED:
            language = theirs[-1]
        said = _conversation(transcript, them="They", last=24)
        same.append(f"You phoned this same place {when}:\n{said}\nIt ended with: {outcome}")
    parts = list(reversed(same))
    if others:
        parts.append("Calls to other places, not this one:\n" + "\n".join(reversed(others)))
    return "\n\n".join(parts), language


def _spoken_time(row: Row) -> str:
    try:
        started = datetime.fromisoformat(str(row["started_at"]))
        minutes = round((datetime.now(UTC) - started).total_seconds() / 60)
    except (KeyError, ValueError, TypeError):
        return "earlier"
    if minutes < 60:
        return f"{max(minutes, 1)} minutes ago"
    return f"on {started:%d %B}" if minutes > 24 * 60 else f"{round(minutes / 60)} hours ago"
