"""Phone calls that Purti makes for an elder during their own call.

Both calls run in this process, so the answer goes straight from one to the other.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

import httpx

from purti_shared.config import Settings
from purti_shared.documents import LANGUAGE_NAMES
from purti_shared.models import Language

from .state import Call

logger = logging.getLogger(__name__)

ANSWER_SECONDS = 45  # A little longer than the api lets the phone ring.
_POLL_SECONDS = 2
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


def call_ended(who: str, outcome: str) -> str:
    return (
        f"Your phone call to {who} has ended. Outcome: {outcome}\n"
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

    def finish(self, outcome: str) -> None:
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
        task = asyncio.create_task(self._follow(outbound))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return {
            "status": "ringing",
            "advice": f"Tell the elder in {LANGUAGE_NAMES[parent.language]}, in one short "
            "sentence, that you are calling now. You do not have the answer yet.",
        }

    def end_all_for(self, parent: Call) -> None:
        """The elder has gone, so there is nobody to bring an answer to."""
        for call in list(self._calls.values()):
            if call.parent is parent:
                call.hang_up.set()
                call.finish("")
                del self._calls[call.id]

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
            await parent.notify(call_ended(who, outcome))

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
