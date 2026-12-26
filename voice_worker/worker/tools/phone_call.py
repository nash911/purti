"""Lets the agent phone a clinic, shop or office on the elder's behalf."""

from purti_shared.documents import LANGUAGE_NAMES

from ..outbound import Errand, OutboundCalls
from ..state import Call
from .registry import Result, Tool


def phone_call_tools(call: Call, outbound: OutboundCalls) -> list[Tool]:
    async def make_phone_call(who: str, goal: str, speak: str, background: str = "") -> Result:
        return await outbound.start(
            call, Errand(who=who, goal=goal, language=speak, background=background)
        )

    async def tell_phone_call(message: str) -> Result:
        return await outbound.tell(call, message)

    tell = Tool(
        name="tell_phone_call",
        description="Pass something to the place you are on the phone with right now: the elder's "
        "answer to their question, or anything the elder wants to add or ask.",
        run=tell_phone_call,
        parameters={
            "message": {
                "type": "string",
                "description": "What the elder decided or wants to know, complete and in English. "
                "Only what they said.",
            }
        },
    )
    make = Tool(
        name="make_phone_call",
        description="Phone a hospital, shop, office or helpline to get something done or find "
        "something out for the elder. You do not need a phone number: the system looks after "
        "that. If the elder asked for the call, use this straight away. If it is your own idea, "
        "ask them first.",
        run=make_phone_call,
        parameters={
            "who": {"type": "string", "description": "Who to call, e.g. City Hospital reception"},
            "goal": {
                "type": "string",
                "description": "What the elder wants to find out, and what they are trying to do "
                "if they said so. Add no dates, names or details that they did not mention.",
            },
            "speak": {
                "type": "string",
                "enum": list(LANGUAGE_NAMES),
                "description": "The language they are most likely to speak there",
            },
            "background": {
                "type": "string",
                "description": "Anything already known that helps the call, such as what an "
                "earlier call found out. Include health details only if the call needs them.",
            },
        },
        optional=("background",),
    )
    return [make, tell]
