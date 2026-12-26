"""Phone calls that Purti makes for an elder during their own call.

Both calls run in this process, so the answer goes straight from one to the other.
"""

import asyncio
import logging
from collections.abc import Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx

from purti_shared.config import Settings
from purti_shared.documents import LANGUAGE_NAMES
from purti_shared.models import Language

from .language import STILL_CHECKING
from .state import Call

logger = logging.getLogger(__name__)

ANSWER_SECONDS = 45  # A little longer than the api lets the phone ring.
_POLL_SECONDS = 2
# While the other person holds: how often to reassure them, and when to stop waiting.
_REASSURE_SECONDS = 15
_HOLD_SECONDS = 60
_MAX_QUESTIONS = 3
_UNREACHABLE = ("busy", "no_answer", "failed", "completed")

_REFUSALS = {
    "outside_window": "Phone calls to other places are closed at this hour. They are possible "
    "from 12 noon to midnight, Indian time.",
    "too_many_calls": "Too many phone calls have been made in the last hour.",
}


@dataclass(frozen=True)
class Errand:
    who: str
    goal: str
    language: Language
    background: str = ""


def place_is_waiting(who: str, question: str) -> str:
    return (
        f"{who} is holding on the phone and needs an answer: {question}\n"
        "Ask the elder now, in one short sentence with the choices they have. When they answer, "
        "pass it on straight away with tell_phone_call."
    )


def call_ended(who: str, outcome: str, elder_has_spoken: bool = True) -> str:
    # The agent has mistaken the place's "yes" for the elder's, so say what is certain.
    not_asked = (
        "The elder was not asked anything during that call. If the outcome says that they chose "
        "or agreed to something they never told you, it is a mistake: ask them now.\n"
    )
    return (
        f"Your phone call to {who} has ended. Outcome: {outcome}\n"
        f"{'' if elder_has_spoken else not_asked}"
        "If the elder still cannot do what they wanted because something was not asked, phone "
        "again now with that as the goal, without asking for permission. Otherwise tell them the "
        "result and what they can do next. Never guess what the call did not find out."
    )


@dataclass
class OutboundCall:
    id: str
    parent: Call
    errand: Errand
    answered: asyncio.Event = field(default_factory=asyncio.Event)
    hang_up: asyncio.Event = field(default_factory=asyncio.Event)
    outcome: asyncio.Future[str] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )

    line: Call | None = None  # The conversation with the place, once they have answered.
    waiting_for_elder: asyncio.Task | None = None
    questions_asked: int = 0
    elder_is_silent: bool = False  # They did not answer the last question in time.
    elder_has_spoken: bool = False  # Whether anything from the elder reached this call.

    @property
    def on_hold(self) -> bool:
        return self.waiting_for_elder is not None and not self.waiting_for_elder.done()

    def stop_waiting(self) -> None:
        if self.waiting_for_elder:
            self.waiting_for_elder.cancel()
            self.waiting_for_elder = None

    def finish(self, outcome: str) -> None:
        self.stop_waiting()
        if not self.outcome.done():
            self.outcome.set_result(outcome)


class OutboundCalls:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._calls: dict[str, OutboundCall] = {}
        self._tasks: set[asyncio.Task] = set()

    def get(self, call_id: str) -> OutboundCall | None:
        return self._calls.get(call_id)

    async def start(self, parent: Call, errand: Errand) -> dict:
        """Start ringing. The outcome reaches the elder's call later, through `parent.notify`."""
        if any(call.parent is parent for call in self._calls.values()):
            return {"error": "You are already on a phone call for the elder. Wait for the answer."}
        outbound = OutboundCall(id=str(uuid4()), parent=parent, errand=errand)
        self._calls[outbound.id] = outbound
        try:
            await parent.store.insert(
                "calls",
                {
                    "id": outbound.id,
                    "session_id": parent.session_id,
                    "elder_id": parent.elder_id,
                    "channel": "outbound_third_party",
                    "direction": "outbound",
                    "parent_call_id": parent.id,
                    "outbound_target_label": errand.who,
                    "started_at": datetime.now(UTC).isoformat(),
                },
            )
            number, refusal = await self._dial(outbound.id)
        except BaseException:
            del self._calls[outbound.id]
            raise
        if refusal:
            del self._calls[outbound.id]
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

    def ask_elder(self, outbound: OutboundCall, question: str) -> dict:
        """Put a question to the elder while the place holds. The answer comes through `tell`."""
        if outbound.on_hold:
            return {"error": "You have already asked the elder. Wait for their answer."}
        if outbound.elder_is_silent:
            return {
                "error": "The elder is not answering, so do not hold again. Ask until when they "
                "can decide, then use finish_call."
            }
        if outbound.questions_asked >= _MAX_QUESTIONS:
            return {"error": "You have asked the elder enough. Finish with what you have."}
        if outbound.parent.notify is None:
            return {"error": "The elder cannot be reached. Go on with what you know."}
        outbound.questions_asked += 1
        outbound.waiting_for_elder = asyncio.create_task(self._hold(outbound, question))
        return {"status": "asking", "advice": "Their answer will reach you as an [Update]."}

    async def tell(self, parent: Call, message: str) -> dict:
        """Pass something from the elder to the call that is running for them."""
        outbound = next((c for c in self._calls.values() if c.parent is parent), None)
        if outbound is None or outbound.outcome.done():
            return {
                "error": "That phone call has already ended.",
                "advice": "If this still needs to reach them, phone again with it as the goal.",
            }
        if outbound.line is None or outbound.line.notify is None:
            return {"error": "Nobody has picked up yet. Try again once they have."}
        outbound.stop_waiting()
        outbound.elder_has_spoken = True
        outbound.elder_is_silent = False
        language = LANGUAGE_NAMES[outbound.line.language]
        news = f"The elder says: {message}\nTell {outbound.errand.who} this now, in {language}."
        self._run(outbound.line.notify(news))
        return {
            "status": "passed on",
            "advice": f"Tell the elder in {LANGUAGE_NAMES[parent.language]}, in a few words, that "
            "you are telling them now. Nothing is booked or settled until the [Update] says so, "
            "so do not say that it is.",
        }

    def end_all_for(self, parent: Call) -> None:
        """The elder has gone, so there is nobody to bring an answer to."""
        for call in list(self._calls.values()):
            if call.parent is parent:
                call.hang_up.set()
                call.finish("")
                del self._calls[call.id]

    def _run(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _hold(self, outbound: OutboundCall, question: str) -> None:
        parent, line = outbound.parent, outbound.line
        # Finding a pause in the elder's call can take a while, so do it alongside.
        self._run(parent.notify(place_is_waiting(outbound.errand.who, question)))
        for _ in range(round(_HOLD_SECONDS / _REASSURE_SECONDS) - 1):
            await asyncio.sleep(_REASSURE_SECONDS)
            if line and line.say:
                await line.say(STILL_CHECKING)
        await asyncio.sleep(_REASSURE_SECONDS)
        outbound.elder_is_silent = True
        if line and line.notify:
            # Not awaited: `tell` may cancel this task, and the news must still arrive.
            self._run(
                line.notify(
                    "The elder has not answered yet. Do not keep the person waiting. Ask whatever "
                    "else you need, such as until when they can decide, then use finish_call."
                )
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
        outcome = await outbound.outcome
        self._calls.pop(outbound.id, None)
        if outbound.hang_up.is_set():
            return
        parent.record("outbound_result", "agent", outcome, payload={"to": who})
        if parent.notify:
            await parent.notify(call_ended(who, outcome, outbound.elder_has_spoken))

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
