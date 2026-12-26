"""Lets the agent phone a clinic, shop or office on the elder's behalf."""

import time

from purti_shared.documents import LANGUAGE_NAMES

from ..outbound import Errand, OutboundCalls
from ..state import Call
from .registry import Result, Tool

# Labels the model is good at choosing. The code decides what each of them allows.
_CHOSEN = (
    "elder_asked_for_it",
    "elder_agreed_to_it",
    "elder_wants_any_nearby_one",
    "i_picked_it_myself",
)
_MEANT_FOR = ("answer_or_wish_for_the_place", "only_thanks", "elder_is_talking_to_purti")


def phone_call_tools(call: Call, outbound: OutboundCalls) -> list[Tool]:
    asked_at: float | None = None  # When Purti was told to let the elder choose.

    async def make_phone_call(
        who: str, place_choice: str, goal: str, speak: str, call_back: bool, background: str = ""
    ) -> Result:
        nonlocal asked_at
        # If the elder has spoken since then, they have had their say.
        had_their_say = asked_at is not None and call.last_heard > asked_at
        if place_choice == "i_picked_it_myself" and not call_back and not had_their_say:
            asked_at = time.monotonic()
            return {
                "error": f"Not called yet. The elder has not chosen {who}. Say in one short "
                "sentence that you found it, and ask if you should call there."
            }
        return await outbound.start(call, Errand(who, goal, speak, background, call_back))

    async def tell_phone_call(message: str, meant_for: str) -> Result:
        if meant_for == "elder_is_talking_to_purti":
            return {
                "error": "Not passed on, because the elder was speaking to you. Reply to them "
                "yourself. If the place is still waiting for an answer, then ask for it again."
            }
        return await outbound.tell(call, message, meant_for == "only_thanks")

    async def stop_phone_call() -> Result:
        return outbound.stop(call)

    tell = Tool(
        name="tell_phone_call",
        description="Pass something to the place you are on the phone with, or phoned last: the "
        "elder's answer to their question, or anything the elder wants to add, ask or confirm. "
        "If that call has ended, this phones them back.",
        run=tell_phone_call,
        parameters={
            "message": {
                "type": "string",
                "description": "What the elder decided or wants to know, complete and in English. "
                "Only what they said, with everything the place asked for that you already know.",
            },
            "meant_for": {
                "type": "string",
                "enum": list(_MEANT_FOR),
                "description": "What the elder's latest words really were. A question, joke or "
                "remark addressed to you is elder_is_talking_to_purti.",
            },
        },
    )
    stop = Tool(
        name="stop_phone_call",
        description="End the phone call you are making, and any that is due next, because the "
        "elder does not want it or that place any more.",
        run=stop_phone_call,
    )
    make = Tool(
        name="make_phone_call",
        description="Phone a hospital, shop, office or helpline to get something done or find "
        "something out for the elder. You do not need a phone number: the system looks after "
        "that. If the elder asked for the call, use this straight away. If it is your own idea, "
        "ask them first. If you are still on another call, this one follows by itself.",
        run=make_phone_call,
        parameters={
            "who": {
                "type": "string",
                "description": "Who to call, e.g. City Hospital reception. "
                "Use the same name as before for the same place.",
            },
            "place_choice": {
                "type": "string",
                "enum": list(_CHOSEN),
                "description": "How this place was chosen. elder_asked_for_it if they named "
                "it or described it, even if you found its full name. If they only want some place "
                "of a kind, such as a shop nearby, choose elder_wants_any_nearby_one and describe "
                "it that way in who. A particular company that only "
                "you came up with is i_picked_it_myself until the elder has agreed to it.",
            },
            "goal": {
                "type": "string",
                "description": "What the elder wants to find out, and what they are trying to do "
                "if they said so. Give every detail they mentioned, such as the date, "
                "and add none that they did not.",
            },
            "speak": {
                "type": "string",
                "enum": list(LANGUAGE_NAMES),
                "description": "The language they are most likely to speak there",
            },
            "call_back": {
                "type": "boolean",
                "description": "true only to phone the very same place that you phoned before. "
                "false for a new or a different place, even of the same kind.",
            },
            "background": {
                "type": "string",
                "description": "Anything already known that helps the call, such as what an "
                "earlier call found out. Include health details only if the call needs them.",
            },
        },
        optional=("background",),
    )
    return [make, tell, stop]
